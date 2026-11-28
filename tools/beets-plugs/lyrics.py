# This file is part of beets.
# Copyright 2016, Adrian Sampson.
#
# Permission is hereby granted, free of charge, to any person obtaining
# a copy of this software and associated documentation files (the
# "Software"), to deal in the Software without restriction, including
# without limitation the rights to use, copy, modify, merge, publish,
# distribute, sublicense, and/or sell copies of the Software, and to
# permit persons to whom the Software is furnished to do so, subject to
# the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
"""Fetches, embeds, and displays lyrics."""
from __future__ import annotations
import gc
import heapq
import inspect
import ipaddress
import itertools
import json
import math
import os
import random
import re
import socket
import sqlite3
import textwrap
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import cache, cached_property, lru_cache, partial, total_ordering
from html import unescape
from itertools import filterfalse, groupby
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, Protocol
from urllib.parse import quote, quote_plus, urlencode, urlparse
import requests
import requests.adapters
import requests.utils
from bs4 import BeautifulSoup
from confuse import Optional
from unidecode import unidecode
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import TimeoutError as Urllib3TimeoutError
from urllib3.util.retry import Retry
from mediafile import MediaFile, UnreadableFileError
import beets
from beets import plugins, ui
from beets.autotag import string_dist
from beets.dbcore import types
from beets.dbcore.query import (
    FalseQuery,
    InQuery,
    InvalidQueryArgumentValueError,
    InvalidQueryError,
)
from beets.library import (
    Item,
    ReadError,
    WriteError,
    parse_query_parts,
    parse_query_string,
)
from beets.util import displayable_path, syspath
from beets.util.config import sanitize_choices
from beets.util.lyrics import INSTRUMENTAL_LYRICS, Lyrics
from ._utils.requests import (
    HTTPNotFoundError,
    RateLimitAdapter,
    RequestHandler,
    TimeoutAndRetrySession,
)
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence
    import confuse
    from beets.importer import ImportTask
    from beets.library import Library
    from beets.logging import BeetsLogger as Logger
    from ._typing import (
        GeniusAPI,
        GoogleCustomSearchAPI,
        JSONDict,
        LRCLibAPI,
        TranslatorAPI,
    )
    HtmlTransformer = Callable[[str], str]
class LyricsCLIOpts(Protocol):
    print: bool
    rest_directory: str | None
    write: bool
    force: bool
    missing_only: bool
    skip_file: str | None
    reset_skips: bool
    threads: int
    error_log: str | None
    log_file: str | None
class CaptchaError(requests.exceptions.HTTPError):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__("Captcha is required", *args, **kwargs)


class SourceUnavailable(Exception):
    """A source could not be asked about this track: it is pausing itself
    (a rate limit, a block) or has no usable API key.

    Not the source failing, so the circuit breaker ignores it, but the
    track's "no lyrics" is then unconfirmed: it is logged ``failed`` and
    kept out of the skip file, so the next run asks again.
    """


@dataclass
class FoundLyrics(Lyrics):
    """:class:`Lyrics` plus what the source matched, for the item log."""

    #: e.g. "Radiohead - Creep (238s) via ytmusic".
    match: str = ""


# Utilities.
#: A title's version marker saying the recording has no vocals:
#: "(Instrumental)", "[Inst.]", "(Instr.)", "- Instrumental Version",
#: "(Off Vocal)", "(track - no vocal)", "(without vocals)".
#: Measured 2026-10-01: LRCLib's entries for such versions often carry the
#: vocal song's lyrics (TWICE "Feel Special (instrumental)", Taylor Swift
#: "Shake It Off (Instrumental)", BTS "Dynamite - Instrumental", Led
#: Zeppelin "Friends (Track - No Vocal)"), at the same length, so neither
#: the name nor the duration check catches them.
INSTRUMENTAL_VERSION_PAT = re.compile(
    r"(?:[(\[]|\s-\s)[^()\[\]]*?"
    r"\b(?:instrumentals?\b|instr?(?:\.|\b)|off[\s-]?vocals?\b"
    r"|(?:no|without)[\s-]vocals?\b)",
    re.IGNORECASE,
)


def is_instrumental_version(title: str | None) -> bool:
    """Whether ``title`` names an instrumental version of a song."""
    return bool(title) and bool(INSTRUMENTAL_VERSION_PAT.search(title))


#: Lyrics text that only says the track is an instrumental:
#: "[Instrumental]", "(instrumental)", "♪ Instrumental ♪".
_INSTRUMENTAL_TEXT = re.compile(r"[\W_]*(?:instrumental|inst)[\W_]*", re.I)


def is_instrumental_text(text: str | None) -> bool:
    """Whether a source's lyrics text is only an instrumental marker.

    Includes KuGou's (via lrcmux) "纯音乐，请欣赏", "pure music, enjoy".
    """
    text = (text or "").strip()
    return bool(text) and (
        bool(_INSTRUMENTAL_TEXT.fullmatch(text))
        or ("纯音乐" in text and len(text) <= 40)
    )


@cache
def _main_artist_re() -> re.Pattern[str]:
    return re.compile(rf"(.*?) {plugins.feat_tokens()}", re.IGNORECASE)


def artist_dist(query: str, result: str | None) -> float:
    """Distance between a searched artist and the one a source names.

    A source often credits only the main artist of "A & B" or "A feat. B"
    (lrcmux always does: "Elton John & Kiki Dee" comes back as "Elton
    John"), so the main artist counts as a match too. It is the same
    artist that the search candidates (``search_pairs``) would try next.
    """
    dist = string_dist(query, result)
    if dist > 0 and result and (m := _main_artist_re().match(query)):
        if main := m[1].strip():
            dist = min(dist, string_dist(main, result))
    return dist
#: "Through the Night (밤편지)": a title with its translation in brackets.
_BRACKETED_ALT = re.compile(r"^(.+?)\s*[(\[]([^()\[\]]+)[)\]]$")


def _is_latin(text: str) -> bool:
    """Whether every letter in ``text`` is Latin (accents included)."""
    return not re.search(r"[^\W\d_A-Za-zÀ-ɏ]", text)


def title_variants(title: str) -> list[str]:
    """``title``, plus both halves of a two-script title such as "Through
    the Night (밤편지)". A same-script one ("Song (Live)") stays whole."""
    variants = [title]
    if m := _BRACKETED_ALT.match(title.strip()):
        outer, inner = m[1].strip(), m[2].strip()
        if _is_latin(outer) != _is_latin(inner):
            variants += [outer, inner]
    return variants


def title_dist(query: str, result: str | None) -> float:
    """Distance between a searched title and the one a source names.

    Sources title K-pop, J-pop and the like either way round: measured
    2026-10-01, LRCLib's entries with lyrics for IU's "밤편지" are titled
    "Through the Night (밤편지)", too far from "밤편지", while the ones flagged
    instrumental (wrongly) are "밤편지 (Through the Night)", close enough: the
    track got the [Instrumental] marker, which is final.
    """
    if result is None:
        return string_dist(query, result)
    return min(
        string_dist(q, r)
        for q in title_variants(query)
        for r in title_variants(result)
    )


#: A title's version parts: "(...)", "[...]" and a " - ..." suffix.
_VERSION_PARTS = re.compile(r"[(\[]([^()\[\]]+)[)\]]|\s-\s([^()\[\]]+)$")
#: A version part that names a mix of the song ("Oliver Lieb Mix", "Deep dub").
_MIX_WORD = re.compile(r"\b(?:re)?mix(?:ed)?\b|\bdub\b|\brework\b|\bbootleg\b",
                       re.IGNORECASE)
#: Words that say what kind of mix it is, not whose: dropped from the name.
_GENERIC_MIX_WORDS = frozenset(
    "mix mixed remix remixed dub edit edited main extended club radio album "
    "single original version vocal instrumental short long full mono stereo "
    "remaster remastered remasters inch".split()
)


def mix_names(title: str | None) -> set[str]:
    """The named mixes a title's version parts give, normalised.

    "Lost Vagueness (Oliver Lieb's main mix)" -> {"oliver lieb"}. A generic
    one ("Radio Mix", "Extended Mix", '7" Mix', "Original Mix") names no
    remixer and gives nothing, as do parts that are no mix at all
    ("feat. X", "2024 Remaster", "Radio Edit").
    """
    names = set()
    for m in _VERSION_PARTS.finditer(title or ""):
        part = m[1] or m[2]
        if not _MIX_WORD.search(part):
            continue
        words = re.findall(r"[a-z0-9]+", unidecode(part).lower().replace("'s", ""))
        name = " ".join(
            w for w in words if w not in _GENERIC_MIX_WORDS and not w.isdigit()
        )
        if name:
            names.add(name)
    return names


def mixes_conflict(title: str | None, result_title: str | None) -> bool:
    """Whether both titles name a mix, and not the same one.

    A source that has no entry for "Lost Vagueness (Maverick Olsen mix)" is
    also asked for "Lost Vagueness" (see :func:`search_pairs`), and its
    "Lost Vagueness (Oliver Lieb Mix)" then passes the name and duration
    checks: another mix, often with other vocals (2026-11-23 sample). A
    remix may still take the original song's lyrics, and the other way round.
    """
    ours, theirs = mix_names(title), mix_names(result_title)
    if not ours or not theirs:
        return False
    return not any(
        a == b or a in b or b in a or string_dist(a, b) <= 0.2
        for a in ours for b in theirs
    )


@contextmanager
def track_title(title: str | None) -> Iterator[None]:
    """Make ``title`` this thread's current track title for
    :func:`conflicts_with_track` while looking its lyrics up."""
    previous = getattr(_TRACK, "title", None)
    _TRACK.title = title
    try:
        yield
    finally:
        _TRACK.title = previous


def conflicts_with_track(searched: str, result_title: str | None) -> bool:
    """:func:`mixes_conflict` against the current track's full title (the
    searched one may have lost its brackets), else the searched one."""
    return mixes_conflict(getattr(_TRACK, "title", None) or searched,
                          result_title)


def search_pairs(item: Item) -> Iterable[tuple[str, list[str]]]:
    """Yield a pairs of artists and titles to search for.
    The first item in the pair is the name of the artist, the second
    item is a list of song names.
    In addition to the artist and title obtained from the `item` the
    method tries to strip extra information like paranthesized suffixes
    and featured artists from the strings and add them as candidates.
    The artist sort name is added as a fallback candidate to help in
    cases where artist name includes special characters or is in a
    non-latin script.
    The method also tries to split multiple titles separated with `/`.

    An instrumental version ("Song (Instrumental)") keeps its marker in
    every title: without it, the vocal song is found, at the same length.
    """
    def generate_alternatives(
        string: str, patterns: Iterable[str]
    ) -> list[str]:
        """Generate string alternatives by extracting first matching group for
        each given pattern.
        """
        alternatives = [string]
        for pattern in patterns:
            match = re.search(pattern, string, re.IGNORECASE)
            if match:
                alternatives.append(match.group(1))
        return alternatives
    title, artist, artist_sort = (
        item.title.strip(),
        item.artist.strip(),
        item.artist_sort.strip(),
    )
    if not title or not artist:
        return ()
    patterns = [
        # Remove any featuring artists from the artists name
        rf"(.*?) {plugins.feat_tokens()}"
    ]
    # Skip various artists
    artists = []
    lower_artist = artist.lower()
    if "various" not in lower_artist:
        artists.extend(generate_alternatives(artist, patterns))
    # Use the artist_sort as fallback only if it differs from artist to avoid
    # repeated remote requests with the same search terms
    artist_sort_lower = artist_sort.lower()
    if (
        artist_sort
        and lower_artist != artist_sort_lower
        and "various" not in artist_sort_lower
    ):
        artists.append(artist_sort)
    patterns = [
        # Remove a parenthesized suffix from a title string. Common
        # examples include (live), (remix), and (acoustic).
        r"(.+?)\s+[(].*[)]$",
        # Remove any featuring artists from the title
        rf"(.*?) {plugins.feat_tokens(for_artist=False)}",
        # Remove part of title after colon ':' for songs with subtitles
        r"(.+?)\s*:.*",
    ]
    titles = generate_alternatives(title, patterns)
    instrumental = is_instrumental_version(title)
    if instrumental:
        titles = [t for t in titles if is_instrumental_version(t)]
    # Check for a dual song (e.g. Pink Floyd - Speak to Me / Breathe)
    # and each of them.
    multi_titles = []
    for title in titles:
        multi_titles.append([title])
        if " / " in title:
            parts = [x.strip() for x in title.split(" / ")]
            if instrumental:
                parts = [p for p in parts if is_instrumental_version(p)]
            if parts:
                multi_titles.append(parts)
    return itertools.product(artists, multi_titles)
def unique_search_candidates(
    pairs: Iterable[tuple[str, list[str]]],
) -> Iterator[tuple[str, str]]:
    """Flatten ``search_pairs`` output into unique (artist, title) tuples.
    The alternative-generating patterns often produce the same artist/title
    combination more than once; each duplicate would cost a full round of
    remote requests across all backends.
    """
    seen: set[tuple[str, str]] = set()
    for artist, titles in pairs:
        for title in titles:
            key = (artist.lower(), title.lower())
            if key not in seen:
                seen.add(key)
                yield artist, title


#: The order the command asks items in, with or without a query: an album's
#: tracks together. ``id`` breaks ties, so the order is the same every run.
#: The unary ``+`` keeps SQLite off the albumartist index: to skip the sort it
#: walked that index and read every row, even for a query of ids (a write
#: batch: ~265s and ~4.7 GB of a 6.5 GB library for ~850 items, 2026-11-28).
#: The order is the same; only the plan changes.
ITEM_ORDER = "+albumartist, album, disc, track, id"


def item_query_clause(parts: Sequence[str]) -> tuple[str, Sequence] | None:
    """A beets item query as one SQL WHERE clause over the ``items`` table
    alone, or None when SQL alone cannot answer it: a flexible attribute, an
    album field (that needs the albums table) or another slow query.

    ``beet`` fetches a query's matches with every column and flexible
    attribute in memory at once: a Genius-backfill partition (an id range of
    240k items of 1.85M) peaked at 4.2 GB that way (2026-11-24) and was
    OOM-killed on the 2-4 GB run hosts. Its ids alone take a few MB.

    A value beets cannot convert (``id:abc``, a bad regex or date) raises
    :class:`InvalidQueryError`, as ``lib.items()`` does, so ``beet`` prints
    "invalid query" rather than a traceback.
    """
    try:
        query, _ = parse_query_parts(list(parts), Item)
    except InvalidQueryArgumentValueError as exc:
        raise InvalidQueryError(list(parts), exc) from exc
    if not query.field_names <= set(Item._fields):
        return None
    where, subvals = query.clause()
    if where is None:
        return None
    return where, subvals


def human_duration(seconds: float) -> str:
    """``45s`` / ``12m`` / ``21.3h``, for log lines."""
    if seconds < 120:
        return f"{seconds:.0f}s"
    if seconds < 7200:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def slug(text: str) -> str:
    """Make a URL-safe, human-readable version of the given text
    This will do the following:
    1. decode unicode characters into ASCII
    2. shift everything to lowercase
    3. strip whitespace
    4. replace other non-word characters with dashes
    5. strip extra dashes
    """
    return re.sub(r"\W+", "-", unidecode(text).lower().strip()).strip("-")
#: LRC timestamp at the start of a line, mirroring ``Lyrics.LINE_PARTS_PAT``.
SYNCED_LINE_PAT = re.compile(r"^\[\d\d:\d\d\.\d{2,3}\]", re.M)
def has_synced_text(text: str | None) -> bool:
    """Return whether the lyrics text contains LRC timestamps.
    Equivalent to ``Lyrics.from_item(item).synced`` but without building a
    ``Lyrics`` object, whose ``__post_init__`` runs (optional) language
    detection over the whole text -- far too expensive for a per-item check.
    """
    return bool(text) and bool(SYNCED_LINE_PAT.search(text))
def file_lacks_sylt(path: bytes | str | None) -> bool:
    """Whether an MP3 at ``path`` has no SYLT frame. Anything else - another
    format (no SYLT there), no ID3 tag, an unreadable file - is False: the
    caller only writes when this says True."""
    if not path or not os.fsdecode(path).lower().endswith(".mp3"):
        return False
    try:
        from mutagen.id3 import ID3

        return not ID3(syspath(path)).getall("SYLT")
    except Exception:
        return False


#: The ``lyrics_<key>`` flexible fields that describe the stored lyrics text.
LYRICS_META_KEYS = (
    "backend",
    "url",
    "instrumental",
    "language",
    "translation_language",
)
def sylt_tag(lyrics: Lyrics | None) -> list[tuple[str, int]]:
    """The ``synced_lyrics`` (SYLT) tag value for stored ``lyrics``.

    Lyrics without timestamps (or none) give ``[]``, never ``None``:
    mediafile 0.17's SYLT field cannot delete itself (its ``delete`` looks
    for the key ``SYLT``, mutagen's is ``SYLT::<lang>``), so ``None`` left
    the old frame -- another mix's synced lyrics under new plain ones.
    Storing an empty list runs ``delall("SYLT")``.
    """
    return lyrics.sylt if lyrics is not None and lyrics.synced else []


#: LRC ID tags: "[ti:Any Colour You Like (1973)]", "[offset:0]".
_LRC_ID_TAG = re.compile(
    r"^\[(?:ti|ar|al|au|by|re|ve|length|offset|la|lang|#)\s*:[^\]\n]*\]$",
    re.I,
)
#: Credit and file-info lines some sources put above the lyrics:
#: "Artist: Daft Punk", "Title: Motherboard", KuGou's "作词 : 米津玄師".
_HEADER_LINE = re.compile(
    r"^(?:artist|album|title|by|lyrics?(?:\s+by)?|music(?:\s+by)?|composer"
    r"|lyricist|written\s+by|作词|作曲|编曲|制作人|词|曲|演唱|原唱|监制|混音"
    r"|作詞|編曲|작사|작곡|편곡)\s*[:：]",
    re.I,
)
#: LRC timestamps at a line's start ("[00:23.54]", "[00:01.00][01:10.00]").
_LEADING_TIMESTAMPS = re.compile(r"^(?:\[\d\d:\d\d[.:]\d{2,3}\]\s*)+")
#: Genius watermarks its lyrics with look-alike characters, which other
#: sources copy: odd spaces, zero-width characters, and Cyrillic letters
#: in Latin text ("m\u0435", "qu\u0435", Lacrimosa's "Du warst \u0455\u043e
#: sch\u00fcchtern"). Measured 2026-10-01: in ~2% of the texts of a
#: 2,030-track run, through lrcmux and LRCLib as well.
_ODD_SPACES = re.compile("[\u00a0\u2000-\u200a\u202f\u205f]")
_ZERO_WIDTH = re.compile("[\u200b\u2060\ufeff]")
_LOOKALIKES_FROM = (
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0458\u0455"
    "\u04bb\u0501\u051b\u051d\u04cf"
    "\u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420\u0421\u0422"
    "\u0425\u0423\u0406\u0408\u0405"
)
_CYRILLIC_LOOKALIKES = str.maketrans(
    _LOOKALIKES_FROM, "aeopcyxijshdqwlABEKMHOPCTXYIJS"
)
_CYRILLIC = re.compile("[\u0400-\u052f]")


def _undo_lookalikes(line: str) -> str:
    """``line`` with Cyrillic look-alikes made Latin, when it is Latin text
    whose only Cyrillic letters are look-alikes. A Russian line always has
    others, so it is left alone."""
    cyrillic = _CYRILLIC.findall(line)
    if (
        cyrillic
        and re.search("[A-Za-z]", line)
        and all(c in _LOOKALIKES_FROM for c in cyrillic)
    ):
        return line.translate(_CYRILLIC_LOOKALIKES)
    return line


def clean_text(
    text: str | None, synced: bool, title: str = "", artist: str = ""
) -> str:
    """A source's lyrics as worth storing, or ``""`` if none are left.

    Drops what sources leave around the words: LRC ID tags, credit and
    file-info header lines, a "<title> Lyrics" heading (and the artist
    line under it), Windows line endings, Genius' look-alike characters,
    stray whitespace, and the LRC timestamps when ``synced`` is false (a
    plain text with timestamps is synced lyrics that beets would write as
    such). Measured 2026-10-01: Daft Punk's "Motherboard" (an instrumental)
    came back as "Artist: Daft Punk / Album: ... / Title: Motherboard", Pink
    Floyd's "Any Colour You Like" as "[ti:...]" tags and the same lines.
    A text with no letters at all ("♫") is no lyrics either.
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _ZERO_WIDTH.sub("", _ODD_SPACES.sub(" ", text))
    lines = []
    for line in text.split("\n"):
        line = _undo_lookalikes(line.strip())
        if _LRC_ID_TAG.match(line):
            continue
        if not synced:
            line = _LEADING_TIMESTAMPS.sub("", line)
        lines.append(line)
    # The header block: credits, file info, a "<title> Lyrics" heading.
    while lines and (
        not (words := _LEADING_TIMESTAMPS.sub("", lines[0]))
        or _HEADER_LINE.match(words)
    ):
        lines.pop(0)
    if lines and title and lines[0].lower().endswith(" lyrics"):
        if string_dist(lines[0][: -len(" lyrics")], title) <= 0.1:
            lines.pop(0)
            if lines and artist and lines[0].lower() == artist.lower():
                lines.pop(0)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return text if re.search(r"[^\W\d_]", text) else ""


class LyricsSession(TimeoutAndRetrySession):
    """Lyrics-specific HTTP session.
    ``TimeoutAndRetrySession`` is a per-class singleton shared by every beets
    plugin. A subclass gets its own singleton instance, so the adapters that
    :meth:`LyricsRequestHandler.create_session` mounts (with a different rate
    limit and retry policy) do not silently replace the default throttling on
    the session used by unrelated plugins.
    """
    #: HTTP(S) proxy for every request on this session (the ``proxy``
    #: option), set by :class:`LyricsPlugin` before any session is created.
    proxy_url: ClassVar[str | None] = None
    #: Hosts asked directly even so (the ``no_proxy`` option, normalised by
    #: :func:`no_proxy_hosts`), set by :class:`LyricsPlugin` with it.
    no_proxy: ClassVar[tuple[str, ...]] = ()
    #: When proxied, the adapter for hosts the proxy cannot reach (see
    #: :func:`bypasses_proxy`), e.g. a local LRCLIB mirror. Set by
    #: :meth:`LyricsRequestHandler.create_session`.
    direct_adapter: requests.adapters.HTTPAdapter | None = None

    def get_adapter(self, url: str) -> requests.adapters.BaseAdapter:
        if self.direct_adapter is not None and bypasses_proxy(url):
            return self.direct_adapter
        return super().get_adapter(url)


#: Name suffixes that only resolve on a private network.
_LOCAL_SUFFIXES = (
    ".localhost", ".local", ".lan", ".internal", ".home.arpa", ".ts.net",
)


def no_proxy_hosts(values: Iterable[str]) -> tuple[str, ...]:
    """The ``no_proxy`` option as host entries: a list, or comma-separated
    text, of host names (each covering its subdomains: ".lrclib.net" and
    "*.lrclib.net" read as "lrclib.net"), IPs, CIDR ranges, or "*" for all.
    A port is dropped: the whole host is asked directly."""
    hosts = []
    for value in values:
        for entry in str(value).split(","):
            entry = entry.strip().lower().removeprefix("*.").lstrip(".")
            if re.fullmatch(r"[^:\[\]]+:\d+", entry):
                entry = entry.rsplit(":", 1)[0]
            if entry:
                hosts.append(entry)
    return tuple(dict.fromkeys(hosts))


def _listed(host: str, entries: Iterable[str]) -> bool:
    """Whether ``host`` is covered by a :func:`no_proxy_hosts` entry.

    "lrclib.net" covers "lrclib.net" and "x.lrclib.net", never
    "notlrclib.net" (requests' own NO_PROXY check would match that)."""
    for entry in entries:
        if entry == "*" or host == entry or host.endswith(f".{entry}"):
            return True
        if "/" in entry:
            with suppress(ValueError):
                network = ipaddress.ip_network(entry, strict=False)
                if ipaddress.ip_address(host) in network:
                    return True
    return False


@lru_cache(maxsize=256)
def _bypasses_proxy(
    scheme: str, netloc: str, no_proxy: tuple[str, ...] = ()
) -> bool:
    url = f"{scheme}://{netloc}/"
    host = (urlparse(url).hostname or "").rstrip(".").lower()
    if _listed(host, no_proxy):
        return True
    try:
        # Loopback, RFC 1918, link-local and the tailnet's 100.64/10.
        if not ipaddress.ip_address(host).is_global:
            return True
    except ValueError:
        if (
            "." not in host            # docker service names, LAN hosts
            or host == "localhost"
            or host.endswith(_LOCAL_SUFFIXES)
        ):
            return True
    return requests.utils.should_bypass_proxies(url, no_proxy=None)


def bypasses_proxy(url: str) -> bool:
    """Whether ``url`` is asked directly although ``proxy`` is set: a host
    in the ``no_proxy`` option or the ``NO_PROXY`` environment variable, or
    one on this machine or its network, which a remote proxy cannot reach
    (an IP outside the public internet, a name with no dot or a local-only
    suffix).

    Sending a local LRCLIB mirror's requests through the rotating proxy
    makes every one of them fail, so the whole source is parked.
    """
    parts = urlparse(url)
    return _bypasses_proxy(parts.scheme, parts.netloc, LyricsSession.no_proxy)


#: Per thread: ``deadline``, the monotonic time the current track's lyrics
#: budget ends (set by :meth:`LyricsPlugin.item_budget`, None = unbounded),
#: and ``guard``, the :class:`_RequestDeadline` of the request in flight.
#: Module-level so every backend's requests see the track they serve.
_TRACK = threading.local()


def budget_left() -> float | None:
    """Seconds this thread's track has left for lyrics; None if unbounded."""
    deadline = getattr(_TRACK, "deadline", None)
    return None if deadline is None else deadline - time.monotonic()


def _within_budget(seconds: float) -> float:
    """``seconds``, cut to what is left of this thread's track budget."""
    left = budget_left()
    return seconds if left is None else max(min(seconds, left), 0.0)


class ItemBudgetSpent(requests.exceptions.Timeout):
    """The track ran out of lyrics time (``per_item_timeout``) mid-request."""


class _RequestDeadline:
    """One request's watchdog: at the track deadline, cut its connection.

    A read timeout restarts with every byte, so a server that trickles its
    headers or body holds a request open forever. Shutting the socket down
    from the watchdog thread ends the blocked read at once, TLS included.

    Only a connection the request still holds is cut: one it has put back
    in the pool may already be serving another thread's request.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn = None
        self.fired = False
        #: The request is over; firing now does nothing.
        self.done = False

    def attach(self, conn) -> bool:
        """Watch ``conn`` from now on; False if the deadline already passed."""
        with self._lock:
            self._conn = conn
            return not self.fired

    def release(self, conn) -> None:
        """``conn`` is going back to the pool: stop watching it."""
        with self._lock:
            if self._conn is conn:
                self._conn = None

    def finish(self) -> None:
        with self._lock:
            self.done = True
            self._conn = None

    def fire(self) -> None:
        # Under the lock, so the connection cannot be released between
        # reading it and cutting it.
        with self._lock:
            if self.done:
                return
            self.fired = True
            sock = getattr(self._conn, "sock", None)
            if sock is not None:
                # The base-class call: SSLSocket.shutdown would also drop
                # its SSL object under the reading thread's feet.
                with suppress(OSError):
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)


class _Watchdog:
    """One daemon thread that fires every request's deadline.

    It replaces a ``threading.Timer`` per request: a thread start costs ~1ms
    (measured), on every one of the millions of requests of a bulk run.
    Finished requests stay in the heap until their deadline comes up, which
    bounds it to the requests of the last ``per_item_timeout`` seconds.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._heap: list[tuple[float, int, _RequestDeadline]] = []
        self._seq = itertools.count()
        self._thread: threading.Thread | None = None

    def watch(self, deadline: float, guard: _RequestDeadline) -> None:
        """Fire ``guard`` at the monotonic time ``deadline``."""
        with self._cond:
            heapq.heappush(self._heap, (deadline, next(self._seq), guard))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="lyrics-deadline", daemon=True
                )
                self._thread.start()
            elif self._heap[0][2] is guard:
                self._cond.notify()  # a new earliest deadline

    def _run(self) -> None:
        while True:
            with self._cond:
                while True:
                    while self._heap and self._heap[0][2].done:
                        heapq.heappop(self._heap)
                    if not self._heap:
                        self._cond.wait()
                        continue
                    wait = self._heap[0][0] - time.monotonic()
                    if wait <= 0:
                        guard = heapq.heappop(self._heap)[2]
                        break
                    self._cond.wait(wait)
            guard.fire()


_WATCHDOG = _Watchdog()


class _GuardedPool:
    """Connection pool mixin that hands each connection to the request's
    :class:`_RequestDeadline`, including the retries urllib3 makes inside
    one request, and takes it back when the connection returns to the
    pool."""

    def _get_conn(self, timeout=None):
        conn = super()._get_conn(timeout)
        guard = getattr(_TRACK, "guard", None)
        if guard is not None and not guard.attach(conn):
            self._put_conn(conn)
            raise Urllib3TimeoutError("out of lyrics time for this track")
        return conn

    def _put_conn(self, conn) -> None:
        if (guard := getattr(_TRACK, "guard", None)) is not None:
            guard.release(conn)
        super()._put_conn(conn)


class _GuardedHTTPPool(_GuardedPool, HTTPConnectionPool):
    pass


class _GuardedHTTPSPool(_GuardedPool, HTTPSConnectionPool):
    pass


_GUARDED_POOLS = {"http": _GuardedHTTPPool, "https": _GuardedHTTPSPool}


class DeadlineAdapter(RateLimitAdapter):
    """Rate-limited adapter whose requests end at the track's deadline.

    Outside a track budget a request behaves exactly as before. Inside one,
    the whole request -- connect, retries, headers and (unless streamed)
    the body -- must finish by the deadline, else it raises
    :class:`ItemBudgetSpent`.
    """

    def init_poolmanager(self, *args, **kwargs) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = _GUARDED_POOLS

    def proxy_manager_for(self, proxy, **kwargs):
        manager = super().proxy_manager_for(proxy, **kwargs)
        manager.pool_classes_by_scheme = _GUARDED_POOLS
        return manager

    def send(
        self, request: requests.PreparedRequest, *args, **kwargs
    ) -> requests.Response:
        deadline = getattr(_TRACK, "deadline", None)
        if deadline is None:
            return super().send(request, *args, **kwargs)
        if deadline <= time.monotonic():
            raise ItemBudgetSpent(
                f"out of lyrics time for this track ({request.url})",
                request=request,
            )
        guard = _RequestDeadline()
        outer = getattr(_TRACK, "guard", None)
        _TRACK.guard = guard
        _WATCHDOG.watch(deadline, guard)
        try:
            response = super().send(request, *args, **kwargs)
            if not kwargs.get("stream"):
                # Session.send reads the body after this returns; read it
                # here instead, while the watchdog still covers it.
                _ = response.content
            return response
        except Exception as exc:
            if guard.fired:
                raise ItemBudgetSpent(
                    f"out of lyrics time for this track ({request.url})",
                    request=request,
                ) from exc
            raise
        finally:
            guard.finish()
            _TRACK.guard = outer


class DirectAdapter(DeadlineAdapter):
    """:class:`DeadlineAdapter` that never uses a proxy, for hosts a remote
    proxy cannot reach (see :func:`bypasses_proxy`)."""

    def send(
        self, request: requests.PreparedRequest, *args, **kwargs
    ) -> requests.Response:
        kwargs["proxies"] = {}
        return super().send(request, *args, **kwargs)


class CappedRetry(Retry):
    """Retry that never sleeps out a whole ``Retry-After``.

    urllib3 sleeps the header's value in full -- ``backoff_max`` caps only the
    computed backoff, not this -- so one 429 carrying ``Retry-After: 3600``
    parks the thread for an hour inside a single request, up to ``total``
    times. Lyrics run inside a beets import that Soularr kills at 900s, and
    no lyrics source is worth waiting on that long: cap the wait and let the
    backend cooldown handle a source that keeps refusing.
    """

    #: Longest a single retry may wait on a Retry-After header.
    RETRY_AFTER_CAP: ClassVar[float] = 30.0
    #: "Busy, retry after N" answers (see :meth:`is_busy`) retried on top of
    #: ``total``: the server is shedding load, not failing. Measured
    #: 2026-10-01 on lrclib.net, which shed 1% to 34% of requests by the
    #: hour: retried at once on a fresh exit, 6 of 690 tracks failed (20%
    #: shed); waiting Retry-After with these retries, 0 of 2,690 (20-28%).
    #: Holding every thread's requests to a busy host as well shed no fewer
    #: and ran 60% slower, so only the refused request waits.
    BUSY_RETRIES: ClassVar[int] = 6
    #: Up to this much is added at random to each busy wait, so threads
    #: that were turned away together do not all come back together.
    BUSY_SPREAD: ClassVar[float] = 0.5

    def __init__(self, *args, busy_left: int | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.busy_left = self.BUSY_RETRIES if busy_left is None else busy_left

    def new(self, **kw):
        kw.setdefault("busy_left", self.busy_left)
        return super().new(**kw)

    @staticmethod
    def is_busy(response) -> bool:
        """``503`` with ``Retry-After``: the server's own load shedding.

        LRCLIB answers so when its uncached lookups are full (at most 32 at
        once, server-wide; the rest wait 250 ms, then get ``Retry-After: 1``),
        for every client and every exit IP alike: waiting helps, another
        exit does not. A local mirror runs the same code.
        """
        return (
            response is not None
            and response.status == 503
            and bool(response.headers.get("Retry-After"))
        )

    def _capped_retry_after(self, response) -> float:
        with suppress(Exception):
            return min(
                super().get_retry_after(response) or 0.0, self.RETRY_AFTER_CAP
            )
        return 1.0

    def get_retry_after(self, response: requests.Response) -> float | None:
        wait = super().get_retry_after(response)
        if wait is None:
            return None
        return _within_budget(min(wait, self.RETRY_AFTER_CAP))

    def get_backoff_time(self) -> float:
        # A sleep is not a socket read, so the request deadline cannot cut
        # it short: never sleep past the track's budget.
        return _within_budget(super().get_backoff_time())

    def increment(self, method=None, url=None, response=None, error=None,
                  _pool=None, _stacktrace=None):
        if self.is_busy(response) and self.busy_left > 0:
            # Not counted against ``total``: spend a busy retry instead.
            spare = self.new(
                total=None if self.total is None else self.total + 1,
                busy_left=self.busy_left - 1,
            )
            return Retry.increment(
                spare, method, url, response, error, _pool, _stacktrace
            )
        return super().increment(
            method, url, response, error, _pool, _stacktrace
        )

    def sleep(self, response=None) -> None:
        if self.is_busy(response):
            # Wait what it asks even when proxied (where Retry-After is
            # otherwise ignored: it applied to the old exit IP).
            time.sleep(_within_budget(
                self._capped_retry_after(response)
                + random.uniform(0, self.BUSY_SPREAD)
            ))
            return
        super().sleep(response)


class RotatingRetry(CappedRetry):
    """Retry that drops the connection a retried response arrived on.
    A rotating proxy pins each connection to one exit IP. urllib3 normally
    returns the connection to the pool, so the retry (or another thread)
    would reuse it and hit the same rate-limited or blocked IP again.
    Closing it makes the pool reconnect through the proxy, which draws a
    fresh exit IP. Not for a busy server (:meth:`CappedRetry.is_busy`): it
    is busy for every exit, and the connection is still good.
    """
    def increment(self, method=None, url=None, response=None, *args, **kwargs):
        if (
            response is not None
            and not self.is_busy(response)
            and (conn := getattr(response, "_connection", None)) is not None
        ):
            conn.close()
        return super().increment(method, url, response, *args, **kwargs)
class LyricsRequestHandler(RequestHandler):
    _log: Logger
    #: Minimum seconds between requests on the shared HTTP session. All
    #: scraping backends share a single session, so this throttle matters
    #: mostly when fetching with multiple threads (``--threads``). Set to 0 to
    #: disable throttling (the default); Genius uses its own session and is
    #: unaffected either way.
    HTTP_RATE_LIMIT: ClassVar[float] = 0.0
    def create_session(self) -> TimeoutAndRetrySession:
        """Mount a rate-limited adapter that also retries on HTTP 429.
        The retry budget is kept small so that an unreachable source fails
        within seconds rather than minutes; the plugin-level backend cooldown
        takes over when a source keeps failing. Connection pools are sized
        for multi-threaded runs so threads reuse keep-alive connections
        instead of re-handshaking TLS (the urllib3 default is 10 per host).
        When proxied, a retry runs on a fresh connection (a fresh exit IP)
        without waiting out ``Retry-After``, which applied to the old IP, and
        a 403 is retried too: sites block a whole exit IP with it, and another
        exit may well get through. The exception is a server shedding load
        (``503`` + ``Retry-After``, :meth:`CappedRetry.is_busy`): it is busy
        for every exit, so the retry waits on the same connection, and such
        answers have retries of their own. Hosts the proxy cannot reach (a
        local mirror, see :func:`bypasses_proxy`) are still asked directly,
        with the unproxied policy.
        """
        session = LyricsSession()
        proxy = LyricsSession.proxy_url
        # Set on every call: the session is a process-wide singleton.
        session.proxies = {"http": proxy, "https": proxy} if proxy else {}

        def adapter(cls: type[DeadlineAdapter], proxied: bool):
            retry = (RotatingRetry if proxied else CappedRetry)(
                total=3,
                backoff_factor=0.5,
                status_forcelist=(
                    [403, 429, 500, 502, 503, 504]
                    if proxied
                    else [429, 500, 502, 503, 504]
                ),
                respect_retry_after_header=not proxied,
            )
            return cls(
                rate_limit=self.HTTP_RATE_LIMIT,
                max_retries=retry,
                pool_connections=16,
                pool_maxsize=64,
            )

        main = adapter(DeadlineAdapter, bool(proxy))
        session.mount("https://", main)
        session.mount("http://", main)
        session.direct_adapter = (
            adapter(DirectAdapter, False) if proxy else None
        )
        return session
    def status_to_error(self, code: int) -> type[requests.HTTPError] | None:
        if err := super().status_to_error(code):
            return err
        if 300 <= code < 400:
            return CaptchaError
        return None
    def debug(self, message: str, *args) -> None:
        """Log a debug message with the class name."""
        self._log.debug(f"{self.__class__.__name__}: {message}", *args)
    def info(self, message: str, *args) -> None:
        """Log an info message with the class name."""
        self._log.info(f"{self.__class__.__name__}: {message}", *args)
    def warn(self, message: str, *args) -> None:
        """Log warning with the class name."""
        self._log.warning(f"{self.__class__.__name__}: {message}", *args)
    @staticmethod
    def format_url(url: str, params: JSONDict | None) -> str:
        if not params:
            return url
        return f"{url}?{urlencode(params)}"
    def get_text(
        self, url: str, params: JSONDict | None = None, **kwargs
    ) -> str:
        """Return text / HTML data from the given URL.
        Set the encoding to None to let requests handle it because some sites
        set it incorrectly.
        """
        url = self.format_url(url, params)
        self.debug("Fetching HTML from {}", url)
        r = self.get(url, **kwargs)
        r.encoding = None
        text = r.text
        r.close()
        return text
    def get_json(
        self, url: str, params: JSONDict | None = None, **kwargs
    ) -> Any:
        """Return JSON data from the given URL."""
        url = self.format_url(url, params)
        self.debug("Fetching JSON from {}", url)
        return super().get_json(url, **kwargs)
    def post_json(
        self, url: str, params: JSONDict | None = None, **kwargs
    ) -> Any:
        """Send POST request and return JSON response."""
        url = self.format_url(url, params)
        self.debug("Posting JSON to {}", url)
        return self.request("post", url, **kwargs).json()
    @contextmanager
    def handle_request(self) -> Iterator[None]:
        try:
            yield
        except requests.JSONDecodeError:
            self.warn("Could not decode response JSON data")
        except requests.RequestException as exc:
            self.warn("Request error: {}", exc)
class BackendClass(type):
    @property
    def name(cls) -> str:
        """Return lowercase name of the backend class."""
        return cls.__name__.lower()
class Backend(LyricsRequestHandler, metaclass=BackendClass):
    config: confuse.Subview
    def __init__(self, config: confuse.Subview, log: Logger) -> None:
        self._log = log
        self.config = config
    @cached_property
    def dist_thresh(self) -> float:
        """Maximum allowed artist/title distance, resolved once per run.
        Cached because confuse lookups are comparatively slow and not
        thread-safe; this is warmed on the main thread before workers start.
        """
        return self.config["dist_thresh"].get(float)
    def warm(self) -> None:
        """Resolve lazily-initialised shared state on the main thread.
        Subclasses that read further config values (or build clients) during
        ``fetch`` must override this and resolve them here, so that worker
        threads never touch confuse or mount session adapters concurrently.
        """
        _ = self.dist_thresh
        _ = self.session
    def paused_for(self) -> float:
        """Seconds until the source will be asked again after pausing itself
        (it raises ``SourceUnavailable`` until then); 0 when it is not
        paused. ``beet lyrics`` waits while every source is paused."""
        return 0.0
    def fetch(
        self, artist: str, title: str, album: str, length: int
    ) -> Lyrics | None:
        """Return lyrics for a song, or ``None`` when no match is found."""
        raise NotImplementedError

    def mismatch(
        self, artist: str, title: str, result_artist: str | None,
        result_title: str | None,
    ) -> str | None:
        """Why a source's answer is not the song searched for, or None.

        The artist may be the main artist only (see :func:`artist_dist`),
        and an instrumental version is never the song itself.
        """
        dist = max(
            artist_dist(artist, result_artist),
            title_dist(title, result_title),
        )
        if dist > self.dist_thresh:
            return (
                f"'{result_artist} - {result_title}'"
                f" (dist {dist:.2f} > {self.dist_thresh:.2f})"
            )
        if is_instrumental_version(result_title) and not (
            is_instrumental_version(title)
        ):
            return f"'{result_artist} - {result_title}' (instrumental version)"
        if conflicts_with_track(title, result_title):
            return f"'{result_artist} - {result_title}' (another mix)"
        return None
@dataclass
@total_ordering
class LRCLyrics:
    """Hold LRCLib candidate data and ranking helpers for matching."""
    #: Percentage tolerance for max duration difference between lyrics and item.
    DURATION_DIFF_TOLERANCE = 0.05
    target_duration: float
    id: int
    duration: float
    instrumental: bool
    plain: str | None
    synced: str | None
    artist_name: str
    track_name: str
    def __lt__(self, other: LRCLyrics) -> bool:
        """Compare two lyrics items by their score."""
        return self.dist < other.dist
    @classmethod
    def verify_synced_lyrics(
        cls, duration: float, lyrics: str | None
    ) -> str | None:
        """Accept synced lyrics only when the final timestamp fits duration."""
        if lyrics and (
            m := Lyrics.LINE_PARTS_PAT.match(lyrics.splitlines()[-1])
        ):
            ts, _ = m.groups()
            if ts:
                mm, ss = map(float, ts.strip("[]").split(":"))
                if 60 * mm + ss <= duration:
                    return lyrics
        return None
    @classmethod
    def make(
        cls, candidate: LRCLibAPI.Item, target_duration: float
    ) -> LRCLyrics:
        """Build a scored candidate from LRCLib payload data.

        An entry whose only text is an instrumental marker ("[Instrumental]",
        "(instrumental)") is an instrumental, not lyrics.
        """
        duration = candidate["duration"] or 0.0
        instrumental = bool(candidate["instrumental"])
        plain, synced = candidate["plainLyrics"], candidate["syncedLyrics"]
        if (
            abs(duration - target_duration)
            <= target_duration * cls.DURATION_DIFF_TOLERANCE
        ):
            # File info and credits only ("Artist: ... / Title: ...") are no
            # lyrics: such an entry must not win over one that has them.
            # Only an entry of the right length can win, so only those are
            # cleaned (~70us a text, ~20 results a search).
            plain = clean_text(plain, synced=False) or None
            synced = clean_text(synced, synced=True) or None
        synced = cls.verify_synced_lyrics(target_duration, synced)
        texts = [
            t for t in (plain, synced and cls._synced_as_plain(synced))
            if t and t.strip()
        ]
        if texts and all(map(is_instrumental_text, texts)):
            instrumental, plain, synced = True, None, None
        return cls(
            target_duration,
            candidate["id"],
            duration,
            instrumental,
            plain,
            synced,
            candidate.get("artistName") or "",
            candidate.get("trackName") or "",
        )
    @cached_property
    def duration_dist(self) -> float:
        """Return the absolute difference between lyrics and target duration."""
        return abs(self.duration - self.target_duration)
    @cached_property
    def has_text(self) -> bool:
        """Return whether this candidate can supply any lyrics.
        LRCLib entries carry track metadata independently of the lyrics
        themselves, so a record may have neither ``plainLyrics`` nor
        ``syncedLyrics`` while ``instrumental`` is still False: the lyrics
        simply have not been contributed. Such a candidate has nothing to
        offer, in contrast to an instrumental track, for which "no lyrics" is
        itself the answer.
        """
        return bool(self.instrumental or self.plain or self.synced)
    @cached_property
    def is_valid(self) -> bool:
        """Return whether the lyrics item is valid.
        Lyrics duration must be within the tolerance defined by
        :attr:`DURATION_DIFF_TOLERANCE`, and the item must be able to supply
        lyrics at all.
        """
        return (
            self.has_text
            and self.duration_dist
            <= self.target_duration * self.DURATION_DIFF_TOLERANCE
        )
    @cached_property
    def dist(self) -> tuple[bool, bool, float]:
        """Distance/score of the given lyrics item.
        Return a tuple with the following values:
        1. Whether the entry is flagged instrumental
        2. Whether synced lyrics are missing
        3. Absolute difference between lyrics and target duration
        Best lyrics match has lyrics, synced ones, and the closest duration
        to ``target_duration``. An entry that only says "instrumental" loses
        to one with lyrics for the same song: the flag is set by whoever
        uploads it, and a wrong one is stored for good (the marker keeps the
        track out of every later run).
        """
        return self.instrumental, not self.synced, self.duration_dist
    @staticmethod
    def _format_synced(synced: str) -> str:
        """Return synced lyrics with surrounding whitespace trimmed."""
        return "\n".join(map(str.strip, synced.splitlines()))
    @staticmethod
    def _synced_as_plain(synced: str) -> str:
        """Return synced lyrics as plain text, without the LRC timestamps."""
        return "\n".join(
            m[2]
            for line in synced.splitlines()
            if (m := Lyrics.LINE_PARTS_PAT.match(line))
        )
    def get_text(self, want_synced: bool) -> str:
        """Return the preferred text form for this candidate."""
        if self.instrumental:
            return INSTRUMENTAL_LYRICS
        if want_synced and self.synced:
            return self._format_synced(self.synced)
        if self.plain:
            return self.plain
        # 'plainLyrics' may be null while synced lyrics are available. Use the
        # latter as the plain text, dropping the timestamps.
        if self.synced:
            return self._synced_as_plain(self.synced)
        # Unreachable for a candidate that passed :attr:`is_valid`, which
        # requires some lyrics to be available. Kept so that this method always
        # returns a string.
        return ""
class LRCLib(Backend):
    """Fetch lyrics from the LRCLib API."""
    DEFAULT_URL = "https://lrclib.net/api"
    #: The endpoints at the default ``lrclib.url``.
    GET_URL = f"{DEFAULT_URL}/get"
    SEARCH_URL = f"{DEFAULT_URL}/search"
    @cached_property
    def base_url(self) -> str:
        """``lrclib.url``: the API root, e.g. a local mirror served from
        LRCLIB's database dump. Resolved once per run (read on worker
        threads).
        """
        return self.config["lrclib"]["url"].get(str).rstrip("/")
    @cached_property
    def get_url(self) -> str:
        return f"{self.base_url}/get"
    @cached_property
    def search_url(self) -> str:
        return f"{self.base_url}/search"
    @cached_property
    def want_synced(self) -> bool:
        """Whether synced lyrics are preferred, resolved once per run.
        Cached (and warmed) because it is read on worker threads.
        """
        return self.config["synced"].get(bool)
    def warm(self) -> None:
        super().warm()
        _ = self.get_url, self.search_url, self.want_synced
    def fetch_candidates(
        self, artist: str, title: str, album: str, length: int
    ) -> Iterator[list[LRCLibAPI.Item]]:
        """Yield lyrics candidates for the given song data.
        I found that the ``/get`` endpoint sometimes returns inaccurate or
        unsynced lyrics, while ``search`` yields more suitable candidates.
        Therefore, we prioritize the latter and rank the results using our own
        algorithm. If the search does not give suitable lyrics, we fall back to
        the ``/get`` endpoint.
        Return an iterator over lists of candidates.
        """
        base_params = {"artist_name": artist, "track_name": title}
        get_params = {**base_params, "duration": length}
        if album:
            get_params["album_name"] = album
        yield self.get_json(self.search_url, params=base_params)
        # /get answers 400 for a duration outside 1-3600s, which no entry
        # can match; asked anyway, each counts against the source, and a
        # few in a row (an album of hour-long mixes) pause it for all.
        if 1 <= length <= 3600:
            with suppress(HTTPNotFoundError):
                yield [self.get_json(self.get_url, params=get_params)]
    @classmethod
    def pick_best_match(cls, lyrics: Iterable[LRCLyrics]) -> LRCLyrics | None:
        """Return best matching lyrics item from the given list."""
        return min((li for li in lyrics if li.is_valid), default=None)
    def verified(
        self, artist: str, title: str, candidates: Iterable[LRCLyrics]
    ) -> list[LRCLyrics]:
        """The usable candidates that are this song.

        Duration and text are checked first: they are cheap, and most
        results fail them. Entries naming the searched artist win; only if
        there are none does one crediting just the main artist of "A & B"
        count (see :func:`artist_dist`), so a duet's own entry is never
        passed over for a solo song of the same name.

        For an instrumental version, only an entry flagged instrumental
        will do: its other entries tend to carry the vocal song's lyrics.
        """
        thresh = self.dist_thresh
        want_instrumental = is_instrumental_version(title)
        exact: list[LRCLyrics] = []
        main_artist: list[LRCLyrics] = []
        rejected: list[LRCLyrics] = []
        for c in candidates:
            if not c.is_valid:
                continue
            if want_instrumental:
                if not c.instrumental:
                    rejected.append(c)
                    continue
            elif is_instrumental_version(c.track_name):
                rejected.append(c)
                continue
            if title_dist(title, c.track_name) > thresh or (
                conflicts_with_track(title, c.track_name)
            ):
                rejected.append(c)
            elif string_dist(artist, c.artist_name) <= thresh:
                exact.append(c)
            elif artist_dist(artist, c.artist_name) <= thresh:
                main_artist.append(c)
            else:
                rejected.append(c)
        if not (exact or main_artist):
            for c in rejected:
                self.debug(
                    "Rejected '{}' - '{}' (not this song)",
                    c.artist_name, c.track_name,
                )
        return exact or main_artist

    def fetch(
        self, artist: str, title: str, album: str, length: int
    ) -> Lyrics | None:
        """Fetch lyrics text for the given song data."""
        evaluate_item = partial(LRCLyrics.make, target_duration=length)
        for group in self.fetch_candidates(artist, title, album, length):
            candidates = map(evaluate_item, group)
            if item := self.pick_best_match(
                self.verified(artist, title, candidates)
            ):
                # LRCLib entries occasionally have a null ``plainLyrics``;
                # skip them so the ``/get`` fallback group is still tried
                # instead of reporting an empty "match".
                if lyrics := item.get_text(self.want_synced):
                    return FoundLyrics(
                        lyrics,
                        self.__class__.name,
                        f"{self.get_url}/{item.id}",
                        match=(
                            f"{item.artist_name} - {item.track_name}"
                            f" ({item.duration:g}s)"
                        ),
                    )
                self.debug(
                    "Best match {} has no lyrics text, skipping", item.id
                )
        return None
class MusiXmatch(Backend):
    URL_TEMPLATE = "https://www.musixmatch.com/lyrics/{}/{}"
    REPLACEMENTS: ClassVar[dict[str, str]] = {
        "['‘’]": "-",
        r"\s+": "-",
        "<": "Less_Than",
        ">": "Greater_Than",
        "#": "Number_",
        r"[\[\{]": "(",
        r"[\]\}]": ")",
    }
    @classmethod
    def encode(cls, text: str) -> str:
        for old, new in cls.REPLACEMENTS.items():
            text = re.sub(old, new, text)
        return quote(unidecode(text))
    @classmethod
    def build_url(cls, *args: str) -> str:
        return cls.URL_TEMPLATE.format(*map(cls.encode, args))
    def fetch(self, artist: str, title: str, *_) -> Lyrics | None:
        if is_instrumental_version(title):
            return None  # lyrics only: it has no answer for an instrumental
        url = self.build_url(artist, title)
        html = self.get_text(url)
        if "We detected that your IP is blocked" in html:
            # An error, not "no lyrics": the track was never looked up.
            raise requests.exceptions.HTTPError(
                "MusiXmatch blocked this IP address"
            )
        m = re.search(
            r'<script\s+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
            html, re.DOTALL
        )
        if not m:
            self.warn("Could not find __NEXT_DATA__ script tag")
            return None
        try:
            data = json.loads(m.group(1))
            # Navigate to the track info
            track_data = data['props']['pageProps']['data']['trackInfo']['data']
            lyrics = track_data['lyrics']['body']
            if (
                lyrics
                and "Instant lyrics for all your music." not in lyrics
                and not is_instrumental_text(lyrics)
            ):
                # Verify the result matches what we asked for
                track = track_data.get("track") or {}
                result_artist = track.get("artistName", "")
                result_title = track.get("name", "")
                if why := self.mismatch(
                    artist, title, result_artist, result_title
                ):
                    self.debug("Rejected {}", why)
                    return None
                return FoundLyrics(
                    lyrics, self.__class__.name, url,
                    match=f"{result_artist} - {result_title}",
                )
        # TypeError covers a null node in the JSON (e.g. ``lyrics: null``
        # for instrumentals), which would otherwise escape and count as a
        # backend failure against the circuit breaker.
        except (KeyError, TypeError, json.JSONDecodeError) as e:
            self.warn("Failed to parse lyrics from JSON: {}", e)
        return None
def apply_transforms(html: str, methods: Iterable[HtmlTransformer]) -> str:
    for method in methods:
        html = method(html)
    return html
class Html:
    collapse_space = partial(re.compile(r"(^| ) +", re.M).sub, r"\1")
    expand_br = partial(re.compile(r"\s*<br[^>]*>\s*", re.I).sub, "\n")
    #: two newlines between paragraphs on the same line (musica, letras.mus.br)
    merge_blocks = partial(
        re.compile(r"(?<!>)(</p><p[^>]*>)+", re.S).sub, "\n\n"
    )
    #: a single new line between paragraphs on separate lines
    #: (paroles.net, sweetslyrics.com, lacoccinelle.net)
    merge_lines = partial(re.compile(r"</p>\s+<p[^>]*>(?!___)").sub, "\n")
    #: remove empty divs (lacoccinelle.net)
    remove_empty_tags = partial(
        re.compile(r"(<(div|span)[^>]*>\s*</\2>)").sub, ""
    )
    #: remove Google Ads tags (musica.com)
    remove_aside = partial(re.compile("<aside .+?</aside>").sub, "")
    #: remove inline script blocks that split lyrics paragraphs
    remove_scripts = partial(
        re.compile(r"<script\b[^>]*>.*?</script\b[^>]*>", re.I | re.S).sub, ""
    )
    #: remove comments that split lyrics paragraphs
    remove_comments = partial(re.compile(r"<!--.*?-->", re.S).sub, "")
    #: remove title-only paragraph from the musica.com lyrics block
    remove_musica_title = partial(
        re.compile(
            r"(<div\s+id=['\"]letra['\"][^>]*>.*?)"
            r"<p>\s*<strong>[^<]+</strong>\s*</p>",
            re.I | re.S,
        ).sub,
        r"\1",
    )
    #: remove non-lyrics explanation blocks (musica.com)
    remove_significado = partial(
        re.compile(
            r"<div\s+id=['\"]significado['\"][^>]*>.*", re.I | re.S
        ).sub,
        "",
    )
    #: remove adslot-Content_1 div from the lyrics text (paroles.net)
    remove_adslot = partial(
        re.compile(r"\n</div>[^\n]+-- Content_\d+ --.*?\n<div>", re.S).sub,
        "\n",
    )
    #: remove text formatting (azlyrics.com, lacocinelle.net)
    remove_formatting = partial(
        re.compile(r" *</?(i|em|pre|strong)[^>]*>").sub, ""
    )
    @classmethod
    def normalize_space(cls, text: str) -> str:
        text = unescape(text).replace("\r", "").replace("\xa0", " ")
        return apply_transforms(text, [cls.collapse_space, cls.expand_br])
    @classmethod
    def remove_ads(cls, text: str) -> str:
        return apply_transforms(text, [cls.remove_aside, cls.remove_adslot])
    @classmethod
    def merge_paragraphs(cls, text: str) -> str:
        return apply_transforms(
            text, [cls.remove_empty_tags, cls.merge_lines, cls.merge_blocks]
        )
class SoupMixin:
    @classmethod
    def pre_process_html(cls, html: str) -> str:
        """Pre-process the HTML content before scraping."""
        return apply_transforms(
            html,
            [
                Html.normalize_space,
                Html.remove_significado,
                Html.remove_scripts,
                Html.remove_musica_title,
            ],
        )
    @classmethod
    def get_soup(cls, html: str) -> BeautifulSoup:
        return BeautifulSoup(cls.pre_process_html(html), "html.parser")
class SearchResult(NamedTuple):
    artist: str
    title: str
    url: str
    @property
    def source(self) -> str:
        return urlparse(self.url).netloc
class SearchBackend(SoupMixin, Backend):
    def check_match(
        self, target_artist: str, target_title: str, result: SearchResult
    ) -> bool:
        """Check if the given search result is a 'good enough' match."""
        if is_instrumental_version(result.title) and not (
            is_instrumental_version(target_title)
        ):
            return False
        if conflicts_with_track(target_title, result.title):
            return False
        max_dist = max(
            artist_dist(target_artist, result.artist),
            title_dist(target_title, result.title),
        )
        if (max_dist := round(max_dist, 2)) <= self.dist_thresh:
            return True
        if math.isclose(max_dist, self.dist_thresh, abs_tol=0.4):
            # log out the candidate that did not make it but was close.
            # This may show a matching candidate with some noise in the name
            self.debug(
                "({0.artist}, {0.title}) does not match ({1}, {2}) but dist"
                " was close: {3:.2f}",
                result,
                target_artist,
                target_title,
                max_dist,
            )
        return False
    def search(self, artist: str, title: str) -> Iterable[SearchResult]:
        """Search for the given query and yield search results."""
        raise NotImplementedError
    def get_results(self, artist: str, title: str) -> Iterable[SearchResult]:
        check_match = partial(self.check_match, artist, title)
        for candidate in self.search(artist, title):
            if check_match(candidate):
                yield candidate
    def fetch(self, artist: str, title: str, *_) -> Lyrics | None:
        """Fetch lyrics for the given artist and title."""
        if is_instrumental_version(title):
            return None  # lyrics pages only: no answer for an instrumental
        for result in self.get_results(artist, title):
            if (
                (html := self.get_text(result.url))
                and (lyrics := self.scrape(html))
                and not is_instrumental_text(lyrics)
            ):
                return FoundLyrics(
                    lyrics, self.__class__.name, result.url,
                    match=f"{result.artist} - {result.title}",
                )
        return None
    @classmethod
    def scrape(cls, html: str) -> str | None:
        """Scrape the lyrics from the given HTML."""
        raise NotImplementedError
class GeniusBlocked(Exception):
    """A Genius host answered 403/429. ``kind`` says which limit it was,
    and that decides the response (see :meth:`Genius.fetch`).

    Three limits exist, and they need opposite handling (measured
    2026-09-19, docs/handoff-2026-09-16-genius-cloudflare-challenge.md §5):

    ``challenge``  403 with ``cf-mitigated: challenge``, on genius.com (its
                   search and lyrics pages). Cloudflare is judging this exit
                   IP's reputation; another exit may well pass.
    ``ip_ban``     Cloudflare error 1015: an HTML 429 with ``Retry-After``
                   (measured 3600s), on either host. This IP is banned for
                   that long. The key has nothing to do with it.
    ``key_quota``  api.genius.com's JSON 429 "API rate limit exceeded": this
                   KEY used its 10,000 calls for the day, from any IP.
                   ``X-Ratelimit-Reset`` says when they come back.
    ``blocked``    any other 403/429.
    """

    CHALLENGE = "challenge"
    IP_BAN = "ip_ban"
    KEY_QUOTA = "key_quota"
    OTHER = "blocked"

    def __init__(
        self,
        status: int,
        host: str,
        retry_after: float | None,
        kind: str = OTHER,
    ):
        super().__init__(f"HTTP {status} from {host}, {kind}")
        self.status = status
        self.host = host
        #: Seconds until the limit lifts, when the response said: Retry-After
        #: for a ban, X-Ratelimit-Reset for a key quota.
        self.retry_after = retry_after
        self.kind = kind

    @staticmethod
    def seconds(value) -> float | None:
        """A header's seconds value, or None (absent, or an HTTP date)."""
        with suppress(TypeError, ValueError):
            return max(float(value), 1.0)
        return None

    #: "... Try again in 2026-09-20 17:23:51 UTC or contact ..."
    _RESET_AT_RE = re.compile(
        r"try again in (\d{4}-\d\d-\d\d \d\d:\d\d(?::\d\d)?) UTC", re.I
    )

    @classmethod
    def _reset_from_message(cls, text: str) -> float | None:
        """Seconds until the reset time named in the quota 429's message."""
        m = cls._RESET_AT_RE.search(text or "")
        if not m:
            return None
        stamp = m[1] if m[1].count(":") == 2 else f"{m[1]}:00"
        with suppress(ValueError):
            at = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            return max((at - datetime.now(timezone.utc)).total_seconds(), 1.0)
        return None

    @classmethod
    def from_response(cls, response: requests.Response) -> GeniusBlocked:
        """Classify a 403/429 response."""
        headers = response.headers
        host = urlparse(response.url).hostname or ""
        ctype = headers.get("content-type", "").lower()
        status = response.status_code
        if status == 403 and headers.get("cf-mitigated") == "challenge":
            return cls(status, host, None, cls.CHALLENGE)
        if status == 429:
            # Both come back with ``server: cloudflare``; the body type is
            # what tells them apart: the quota is the API's own JSON error,
            # the ban is Cloudflare's HTML error page.
            if "json" in ctype or headers.get("X-Ratelimit-Remaining") == "0":
                reset = cls.seconds(headers.get("X-Ratelimit-Reset"))
                if reset is None:
                    reset = cls._reset_from_message(response.text)
                return cls(status, host, reset, cls.KEY_QUOTA)
            if "html" in ctype:
                return cls(
                    status, host,
                    cls.seconds(headers.get("Retry-After")),
                    cls.IP_BAN,
                )
        return cls(status, host, cls.seconds(headers.get("Retry-After")))

    @classmethod
    def check_response(cls, response: requests.Response, *args, **kwargs):
        """``requests`` response hook raising on 403/429 responses, and on
        other error statuses (:class:`GeniusHTTPError`).

        lyricsgenius never checks the status of lyrics page scrapes (a
        block page just yields no lyrics) and folds API errors into an
        AssertionError without the URL, so the hook is the only place that
        can tell which host refused the request, and why.
        """
        status = response.status_code
        if status in (403, 429):
            # Read the (small) body so the connection returns to the pool.
            _ = response.content
            raise cls.from_response(response)
        if status >= 500 or (
            status >= 400
            and status not in (401, 404)
            and urlparse(response.url).hostname != Genius.API_HOST
        ):
            # A song page that errored (Genius or the proxy, e.g. 502) has
            # no lyrics in it, which lyricsgenius returns as "no lyrics":
            # the track would be skip-listed for good. A 404 is a real
            # miss; a 401 on the API is the key, classified as fatal.
            _ = response.content
            raise GeniusHTTPError(
                f"HTTP {status} from {urlparse(response.url).hostname}"
            )


class GeniusHTTPError(Exception):
    """A Genius host answered with an error status: not an answer.

    Deliberately not a ``requests`` exception: lyricsgenius catches
    ``HTTPError`` around its requests and turns it into a bare
    AssertionError.
    """
class Genius(Backend):
    """Fetch lyrics using the lyricsgenius package."""

    #: Seconds a rate-limited key sits out before rotation may use it again,
    #: when the response carries no usable ``Retry-After`` value.
    KEY_COOLDOWN_SECONDS: ClassVar[float] = 60.0
    #: Longest a single ``fetch`` call is willing to sleep when *every* key
    #: is rate-limited. Beyond this the item is given up (other backends and
    #: later items will retry Genius once the cooldown lapses).
    MAX_RATE_LIMIT_WAIT: ClassVar[float] = 65.0
    #: The only host lyricsgenius sends the API key to. Searches go through
    #: genius.com's public API and lyrics are scraped from genius.com pages,
    #: both unauthenticated and limited per IP, so rotating keys cannot help.
    API_HOST: ClassVar[str] = "api.genius.com"
    #: Default for ``genius_rotations``: when proxied, how many fresh
    #: connections (so fresh exit IPs) one ``fetch`` may try after a
    #: Cloudflare challenge or ban before giving up on THAT item. Measured:
    #: roughly 1 exit in 3-5 passes the challenge, so 8 succeeds ~85-95% of
    #: the time, at ~0.5-1s per try. A bound, not a loop, because the
    #: balancer may hand back the same lane.
    MAX_PROXY_ROTATIONS: ClassVar[int] = 8
    #: Items in a row that must use up their rotations before Genius pauses:
    #: at that point every exit tried is refusing, so each further item
    #: would only spend 1 + rotations requests for nothing.
    EXHAUSTED_STREAK: ClassVar[int] = 5
    #: How long that pause lasts.
    STREAK_PAUSE_SECONDS: ClassVar[float] = 600.0
    #: Items in a row that must use up their rotations ON ONE THREAD before
    #: that thread alone stops using Genius. Measured: HAProxy's leastconn
    #: never hands a new connection an exit another thread holds open, so
    #: once the few exits that pass Cloudflare are all held (about 3 of 13),
    #: a further thread's retries cycle only through challenged exits. Its
    #: rotations are then wasted however many it gets, while the other
    #: threads' successes keep resetting the Genius-wide streak above.
    THREAD_GIVE_UP_STREAK: ClassVar[int] = 2
    #: How long such a thread stops rotating. It still asks once per item,
    #: on whatever exit its connection gets, and the first answer ends the
    #: pause: measured 2026-10-01, a thread that paused 20s into a run
    #: failed 22 items over its 10 minutes while the other threads'
    #: requests passed ~90% of the time.
    THREAD_PAUSE_SECONDS: ClassVar[float] = 600.0
    #: Unproxied, a challenge means THE IP is challenged; nothing changes by
    #: retrying soon, so pause Genius this long (a challenge has no
    #: Retry-After). An unproxied 1015 ban honours its Retry-After instead.
    CHALLENGE_PAUSE_SECONDS: ClassVar[float] = 600.0
    #: Default for ``genius_min_interval``: minimum seconds between requests
    #: on one client's connection (one exit IP). Cloudflare banned an IP for
    #: an hour at ~500 requests in ~50s (peak ~20/s); one thread through the
    #: rotator runs at ~1/s, so 0.5s only stops a fast path creeping up.
    MIN_REQUEST_INTERVAL: ClassVar[float] = 0.5

    #: lyricsgenius raises ``AssertionError("Unexpected response status
    #: code: <code>. ... Response body ... headers ...")`` for non-200
    #: responses; extract the status from the front of the message rather
    #: than matching bare numbers, which could appear in the echoed body or
    #: headers (e.g. a Content-Length of 429).
    _STATUS_RE = re.compile(r"unexpected response status code: (\d+)")
    #: Message phrases that mean the key itself is invalid.
    _FATAL_KEY_RE = re.compile(
        r"unauthorized|invalid[ _]token|invalid api key"
    )
    #: Message phrases that mean the key is (temporarily) rate-limited.
    _RATE_LIMIT_RE = re.compile(r"rate limit|too many requests")
    #: Best-effort Retry-After extraction from the echoed response headers.
    _RETRY_AFTER_RE = re.compile(r"retry-after'?\s*[:=]?\s*'?(\d+)")

    def __init__(self, config: confuse.Subview, log: Logger) -> None:
        super().__init__(config, log)
        self._genius_clients: list | None = None
        self._genius_counter = itertools.count()
        self._lock = threading.Lock()
        #: Per-client locks so a single lyricsgenius client is never used by
        #: two threads at once -- its requests.Session is not thread-safe.
        self._client_locks: dict[int, threading.Lock] = {}
        #: Monotonic deadlines before which a rate-limited client must not
        #: be used. Rate limits are temporary, so unlike an invalid key the
        #: client is kept and rejoins the rotation once the deadline passes.
        self._client_cooldown: dict[int, float] = {}
        #: Monotonic deadline before which no client may be used, set when
        #: genius.com blocks this IP (affects every key equally).
        self._blocked_until = 0.0
        #: Which thread each client (by id) belongs to. A thread keeps its
        #: client, and so its kept-alive connection and whatever exit IP that
        #: connection landed on: the challenge is about the IP, not the key,
        #: so switching keys per song only throws a working exit away.
        self._client_owner: dict[int, int] = {}
        #: Items in a row that gave up after using all their rotations.
        self._exhausted_streak = 0
        #: The same per thread (by thread id), and until when a thread that
        #: kept giving up stays off Genius.
        self._thread_streak: dict[int, int] = {}
        self._thread_paused_until: dict[int, float] = {}
        #: Why Genius cannot be used, when ``genius_available`` is False.
        self._unavailable = "no usable API key"

    def warm(self) -> None:
        super().warm()
        _ = self.genius_available, self.max_rotations, self.min_interval

    def paused_for(self) -> float:
        """While genius.com blocks every exit (``_block_all``) or every key
        is rate-limited, the seconds until a client may be used again."""
        with self._lock:
            clients = self._genius_clients
            if not clients:
                # No key at all: unusable for good, waiting fixes nothing.
                return 0.0
            now = time.monotonic()
            if self._blocked_until > now:
                return self._blocked_until - now
            soonest = min(
                self._client_cooldown.get(id(c), 0.0) for c in clients
            )
            return max(soonest - now, 0.0)

    @cached_property
    def max_rotations(self) -> int:
        """``genius_rotations``: fresh connections one item may try."""
        return max(self.config["genius_rotations"].get(int), 0)

    @cached_property
    def min_interval(self) -> float:
        """``genius_min_interval``: seconds between requests per client."""
        return max(self.config["genius_min_interval"].as_number(), 0.0)
    @cached_property
    def proxy_url(self) -> str | None:
        """HTTP(S) proxy that every Genius request is routed through:
        ``genius_proxy``, falling back to the plugin-wide ``proxy``."""
        return (
            self.config["genius_proxy"].get()
            or self.config["proxy"].get()
            or None
        )
    @staticmethod
    def _mask_proxy(url: str) -> str:
        """Return the proxy URL with any credentials removed, for logging."""
        parts = urlparse(url)
        if parts.password is None and parts.username is None:
            return url
        netloc = parts.hostname or ""
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        return parts._replace(netloc=f"***@{netloc}").geturl()
    @cached_property
    def _direct_adapter(self) -> DeadlineAdapter:
        """The one adapter of every client when Genius is asked directly:
        one ``genius_min_interval`` pace for this host's IP. A backfill host
        ran 0.3 tracks/s on one thread (2026-11-24): lrcmux takes ~1.6 s an
        answer, and Genius sat idle meanwhile."""
        return DeadlineAdapter(rate_limit=self.min_interval)

    def _make_client(self, api_key: str):
        """Create a lyricsgenius client with the given API key."""
        import lyricsgenius
        kwargs = {
            "timeout": 15,
            # lyricsgenius sleeps this long after every request, holding the
            # client; the adapter mounted below already paces the client.
            "sleep_time": 0,
            "remove_section_headers": True,
            "skip_non_songs": True,
            "excluded_terms": ["(Remix)", "(Live)"],
        }
        if self.proxy_url:
            kwargs["proxy"] = {"http": self.proxy_url, "https": self.proxy_url}
        # lyricsgenius < 3.12 prints progress to stdout unless told not to;
        # 3.12 removed ``verbose`` in favour of (silent by default) logging.
        params = inspect.signature(lyricsgenius.Genius.__init__).parameters
        if "verbose" in params:
            kwargs["verbose"] = False
        client = lyricsgenius.Genius(api_key, **kwargs)
        # Proxied, one client = one connection = one exit IP, so pacing the
        # client paces that IP. Direct, every client leaves from this host's
        # one IP: they share one adapter, so one pace for the IP whatever
        # the thread count (threads then overlap the other sources' waits
        # instead of multiplying Genius requests). The adapter also ends a
        # request at the track's deadline. It survives ``_session.close()``.
        adapter = (
            DeadlineAdapter(rate_limit=self.min_interval)
            if self.proxy_url else self._direct_adapter
        )
        client._session.mount("https://", adapter)
        client._session.mount("http://", adapter)
        client._session.hooks["response"].append(
            partial(self._on_response, client)
        )
        return client

    def _on_response(self, client, response: requests.Response, *args, **kwargs):
        """Response hook: raise :class:`GeniusBlocked` on 403/429, and retire
        a key the moment the API says it has no calls left.

        Every successful API response carries ``X-Ratelimit-Remaining`` and
        ``-Reset``, so a key is rested at ``Remaining: 0`` rather than after
        spending one more (charged) call on a 429.
        """
        GeniusBlocked.check_response(response)
        if (
            response.status_code == 200
            and urlparse(response.url).hostname == self.API_HOST
            and response.headers.get("X-Ratelimit-Remaining") == "0"
        ):
            reset = GeniusBlocked.seconds(
                response.headers.get("X-Ratelimit-Reset")
            )
            self._cooldown_client(
                client, reset or self.KEY_COOLDOWN_SECONDS,
                "has used its daily quota",
            )
    @cached_property
    def genius_available(self) -> bool:
        """Initialize genius clients lazily, return True if available."""
        try:
            import lyricsgenius  # noqa: F401
        except ImportError:
            self.warn("lyricsgenius package not installed")
            self._unavailable = "lyricsgenius is not installed"
            return False
        keys = []
        # Load keys from file if configured.
        keys_file = self.config["genius_api_keys_file"].get()
        if keys_file:
            keys_path = Path(keys_file).expanduser()
            if keys_path.exists():
                with open(keys_path, encoding="utf-8") as f:
                    keys = [
                        line.strip() for line in f
                        if line.strip() and not line.startswith("#")
                    ]
                self.info("Loaded {} Genius API keys from {}", len(keys), keys_path)
            else:
                self.warn("Genius API keys file not found: {}", keys_path)
        # Fall back to single key from config.
        if not keys:
            single_key = self.config["genius_api_key"].get()
            if single_key:
                keys = [single_key]
        if not keys:
            self.warn("No Genius API keys configured")
            return False
        try:
            self._genius_clients = [self._make_client(k) for k in keys]
            self.info(
                "Initialized {} Genius client(s)", len(self._genius_clients)
            )
            if self.proxy_url:
                self.info(
                    "Routing Genius requests through proxy {}",
                    self._mask_proxy(self.proxy_url),
                )
            return True
        except Exception as e:
            self.warn("Failed to initialize lyricsgenius: {}", e)
            self._unavailable = f"lyricsgenius failed to start: {e}"
            return False
    def _classify_error(self, exc: Exception) -> str | None:
        """Classify an exception as ``"fatal"``, ``"rate_limited"``, an IP
        limit (``"challenge"``, ``"ip_ban"``, ``"blocked"``) or None.
        ``"fatal"`` means the key itself is invalid and should be removed;
        ``"rate_limited"`` means THE KEY should cool down (its daily quota,
        or another key-level limit); the IP kinds mean an exit IP was
        refused, which no key change can fix; ``None`` means a transient
        error (network, parsing, 5xx).
        """
        if isinstance(exc, GeniusHTTPError):
            return None
        if isinstance(exc, GeniusBlocked):
            if exc.kind == GeniusBlocked.KEY_QUOTA:
                return "rate_limited"
            if exc.kind in (GeniusBlocked.CHALLENGE, GeniusBlocked.IP_BAN):
                # A 1015 ban on api.genius.com used to land in the branch
                # below and rest the KEY for the ban's hour.
                return exc.kind
            # Unrecognised 403/429: the API authenticates by key, the web
            # host does not, so attribute it accordingly.
            if exc.host == self.API_HOST:
                return "rate_limited"
            return "blocked"
        msg = str(exc).lower()
        status = None
        response = getattr(exc, "response", None)
        if response is not None:
            status = getattr(response, "status_code", None)
        if status is None:
            # lyricsgenius raises ``HTTPError(status_code, message)`` (the
            # code is args[0]) or an AssertionError with the status embedded
            # in the message; it never attaches a response object.
            args = getattr(exc, "args", ())
            if args and isinstance(args[0], int):
                status = args[0]
            elif m := self._STATUS_RE.search(msg):
                status = int(m[1])
        if status == 401:
            return "fatal"
        if status in (403, 429):
            # 403 is usually a temporary block (e.g. Cloudflare rating the
            # scrape requests, which is per-IP, not per-key), so treat it
            # like a rate limit rather than discarding the key: removing
            # keys on an IP-level block would wipe out the whole rotation.
            return "rate_limited"
        if status is not None:
            return None
        if self._FATAL_KEY_RE.search(msg):
            return "fatal"
        if self._RATE_LIMIT_RE.search(msg):
            return "rate_limited"
        return None
    def _cooldown_seconds(self, exc: Exception) -> float:
        """Return how long to rest a rate-limited key, honouring Retry-After."""
        if isinstance(exc, GeniusBlocked):
            return exc.retry_after or self.KEY_COOLDOWN_SECONDS
        if m := self._RETRY_AFTER_RE.search(str(exc).lower()):
            with suppress(ValueError):
                return max(float(m[1]), 1.0)
        return self.KEY_COOLDOWN_SECONDS
    @staticmethod
    def _short_error(exc: Exception) -> str:
        """One-line, truncated exception text for logging.
        lyricsgenius embeds the full response body (which can be a whole
        Cloudflare HTML page) and headers in its error messages.
        """
        text = " ".join(str(exc).split())
        return text if len(text) <= 300 else f"{text[:300]}..."
    def _remove_client(self, client) -> None:
        """Remove a client with an invalid key from the rotation."""
        with self._lock:
            if client in self._genius_clients:
                self._genius_clients.remove(client)
                self._client_locks.pop(id(client), None)
                self._client_cooldown.pop(id(client), None)
                self._client_owner.pop(id(client), None)
                remaining = len(self._genius_clients)
                self.warn(
                    "Removed failed Genius API key, {} key(s) remaining",
                    remaining,
                )
                if remaining == 0:
                    self.warn("All Genius API keys exhausted")
    _duration = staticmethod(human_duration)

    def _cooldown_client(
        self, client, seconds: float, why: str = "is rate-limited"
    ) -> None:
        """Put a key's client on a timed cooldown (logged once per rest)."""
        with self._lock:
            now = time.monotonic()
            already = self._client_cooldown.get(id(client), 0.0) > now
            self._client_cooldown[id(client)] = now + seconds
        if not already:
            self.warn(
                "Genius API key {}, resting it for {}", why,
                self._duration(seconds),
            )

    def _block_all(
        self, exc: GeniusBlocked, seconds: float,
        why: str = "Genius is refusing requests from this IP",
    ) -> None:
        """Pause every client, for a limit that no key or exit change fixes.

        Warns only when a new block starts, so threads that hit the same
        block concurrently do not each log it.
        """
        with self._lock:
            now = time.monotonic()
            starting = self._blocked_until <= now
            self._blocked_until = max(self._blocked_until, now + seconds)
        if starting:
            self.warn(
                "{} ({}), pausing Genius for {}",
                why, exc, self._duration(seconds),
            )

    def _item_done(self, exc: GeniusBlocked | None = None) -> None:
        """Record how an item ended for the give-up streak.

        ``exc`` set means the item used every rotation and gave up. After
        ``EXHAUSTED_STREAK`` such items in a row, every exit tried is
        refusing, so Genius pauses instead of spending 1 + rotations
        requests per item for nothing. Anything else ends the streak.
        """
        me = threading.get_ident()
        with self._lock:
            if exc is None:
                self._exhausted_streak = 0
                self._thread_streak[me] = 0
                # Genius answered: a paused thread rotates again.
                self._thread_paused_until.pop(me, None)
                return
            self._exhausted_streak += 1
            tripped = self._exhausted_streak >= self.EXHAUSTED_STREAK
            if tripped:
                self._exhausted_streak = 0
            mine = self._thread_streak.get(me, 0) + 1
            thread_tripped = not tripped and mine >= self.THREAD_GIVE_UP_STREAK
            self._thread_streak[me] = 0 if thread_tripped else mine
            if thread_tripped:
                self._thread_paused_until[me] = (
                    time.monotonic() + self.THREAD_PAUSE_SECONDS
                )
        if thread_tripped:
            self.info(
                "{} items in a row on this thread found no exit IP that"
                " Genius would serve; this thread stops trying other exits"
                " for {}, asking once per item until Genius answers (the"
                " exits that pass are likely held by other threads)",
                mine, self._duration(self.THREAD_PAUSE_SECONDS),
            )
        if tripped:
            self._block_all(
                exc, self.STREAK_PAUSE_SECONDS,
                f"{self.EXHAUSTED_STREAK} items in a row found no exit IP"
                " that Genius would serve",
            )
    def _next_genius(self) -> tuple[object | None, float | None]:
        """Return ``(client, None)`` for the next usable client.
        Rate-limited clients are skipped. When every client is cooling down
        (or genius.com is blocking this IP), return ``(None, wait)`` where
        ``wait`` is the seconds until a client may be used again; when no
        clients remain at all, return ``(None, None)``.
        Thread-safe: uses a lock to handle concurrent access during
        client removal.
        """
        with self._lock:
            clients = self._genius_clients
            if not clients:
                return None, None
            now = time.monotonic()
            if self._blocked_until > now:
                return None, self._blocked_until - now
            me = threading.get_ident()

            def usable(c) -> bool:
                return self._client_cooldown.get(id(c), 0.0) <= now

            # Keep this thread's client while it is usable: its connection
            # holds an exit IP that has been working.
            for client in clients:
                if self._client_owner.get(id(client)) == me and usable(client):
                    return client, None
            # Otherwise take a usable client no other thread owns (so two
            # threads never queue on one client lock), else any usable one.
            soonest = math.inf
            fallback = None
            for _ in range(len(clients)):
                idx = next(self._genius_counter) % len(clients)
                client = clients[idx]
                if not usable(client):
                    soonest = min(
                        soonest, self._client_cooldown.get(id(client), 0.0)
                    )
                    continue
                owner = self._client_owner.get(id(client))
                if owner is None or owner == me:
                    self._claim(client, me)
                    return client, None
                fallback = fallback or client
            if fallback is not None:
                self._claim(fallback, me)
                return fallback, None
            return None, max(soonest - now, 0.0)

    def _claim(self, client, thread_id: int) -> None:
        """Make ``client`` this thread's own (caller holds ``_lock``)."""
        for cid, owner in list(self._client_owner.items()):
            if owner == thread_id:
                del self._client_owner[cid]
        self._client_owner[id(client)] = thread_id
    def _client_lock_for(self, client) -> threading.Lock:
        """Return (creating if needed) the dedicated lock for a client."""
        with self._lock:
            return self._client_locks.setdefault(id(client), threading.Lock())
    def _search(self, client, artist: str, title: str) -> Lyrics | None:
        """Perform a search with a specific client. Returns lyrics or None.

        ``get_full_info=False``: the search hit already has the artist,
        title, URL and lyrics state, and the full info is a call to
        api.genius.com, the only one that spends the key's 10,000 a day.
        Searches and lyrics pages are on genius.com, limited per IP only.

        With lyricsgenius' own client the hit is checked BEFORE its lyrics
        page is fetched (:meth:`_search_checked`): ``search_song`` fetches
        the page of whatever it picked, and most of the backfill's picks
        are then rejected here, one paced request each for nothing.
        """
        if hasattr(client, "_get_item_from_search_response"):
            return self._search_checked(client, artist, title)
        song = client.search_song(title, artist, get_full_info=False)
        if not (song and song.lyrics):
            return None
        result_artist = getattr(song, "artist", "")
        result_title = getattr(song, "title", "")
        if why := self.mismatch(artist, title, result_artist, result_title):
            self.debug("Rejected {}", why)
            return None
        return self._found(song.lyrics, song.url, result_artist, result_title)

    def _found(self, text: str, url: str, result_artist: str,
               result_title: str) -> Lyrics | None:
        lyrics_text = self._clean_lyrics(text)
        if lyrics_text and not is_instrumental_text(lyrics_text):
            return FoundLyrics(
                lyrics_text, self.__class__.name, url,
                match=f"{result_artist} - {result_title}",
            )
        return None

    def _search_checked(self, client, artist: str,
                        title: str) -> Lyrics | None:
        """lyricsgenius' ``search_song(title, artist, get_full_info=False)``
        (3.x), picking the same hit the same way, with :meth:`mismatch`
        moved before the lyrics page: a rejected hit costs no page request.

        Per candidate that is 1-2 requests instead of 2-3. Measured
        2026-11-24 on the backfill: 0.3 tracks/s at 1 request/s, 1.77
        candidates a track (3,000 sampled tracks without lyrics).
        """
        from lyricsgenius.utils import clean_str

        term = f"{title} {artist}".strip()
        info = client._get_item_from_search_response(
            client.search_all(term), title, type_="song", result_type="title"
        )
        if info is None:
            # search_song's second try, when the multi search had no song.
            hits = client.search(term).get("hits") or []
            info = next(
                (h["result"] for h in hits
                 if clean_str(h["result"].get("title", "")) == clean_str(title)),
                None,
            ) or next(
                (h["result"] for h in hits
                 if "primary_artist" in h["result"] and "url" in h["result"]),
                None,
            )
        if info is None:
            return None
        if client.skip_non_songs and not client._result_is_lyrics(info):
            return None
        result_artist = (info.get("primary_artist") or {}).get("name", "")
        result_title = info.get("title", "")
        if why := self.mismatch(artist, title, result_artist, result_title):
            self.debug("Rejected {}", why)
            return None
        if info.get("lyrics_state") != "complete" or info.get("instrumental"):
            return None
        text = client.lyrics(song_url=info["url"])
        if not text:
            return None
        return self._found(text, info["url"], result_artist, result_title)
    def _out_of_time(self) -> bool:
        """Whether this thread's track has spent its lyrics budget."""
        left = budget_left()
        return left is not None and left <= 0

    def fetch(self, artist: str, title: str, *args) -> Lyrics | None:
        """Fetch lyrics using lyricsgenius.

        Each thread keeps one key, and so one kept-alive connection and one
        exit IP, for as long as it works. What happens on a refusal depends
        on which limit it was (see :class:`GeniusBlocked`):

        * key quota / key rate limit: rest THAT key (until the reset the API
          reports) and move this thread to another key.
        * Cloudflare challenge or ban, proxied: drop the connection and retry
          at once on a new exit, up to ``genius_rotations`` times; then skip
          this item only. ``THREAD_GIVE_UP_STREAK`` skipped items in a row on
          one thread stop that thread rotating for ``THREAD_PAUSE_SECONDS``
          (the passing exits are held by other threads): it asks once per
          item, and the first answer ends the pause; ``EXHAUSTED_STREAK``
          in a row across all threads pause Genius for ``STREAK_PAUSE_SECONDS``.
        * the same, unproxied: it is this machine's IP, so pause Genius.
        * invalid key: remove it.

        When every key is resting, wait (once, bounded) for the soonest to
        come back before giving up on this item.

        Nothing here outlives the track's lyrics budget: once it is spent,
        no further rotation, key or wait is tried, and the item does not
        count towards either give-up streak (it never tried every exit).

        ``None`` means Genius answered: no such song, or not this one.
        Not asking at all (a pause, no usable key) raises
        :class:`SourceUnavailable`, running out of time
        :class:`ItemBudgetSpent`, and failing on every key the last error,
        so the track is not taken for one Genius has no lyrics for.
        """
        if is_instrumental_version(title):
            # lyricsgenius skips instrumentals: there is nothing to ask.
            return None
        if not self.genius_available or not self._genius_clients:
            raise SourceUnavailable(self._unavailable)
        with self._lock:
            paused = (
                self._thread_paused_until.get(threading.get_ident(), 0.0)
                - time.monotonic()
            )
        # A paused thread asks once, without rotating: one request per item
        # finds out when an exit that Genius serves is free again.
        probing = paused > 0
        self.debug("Fetching from Genius: {} - {}", artist, title)
        # Try each remaining client at most once. ``tries`` counts failures
        # against clients still in the rotation, so removing an invalid key
        # shrinks both sides and the other keys still get their turn.
        attempt = 0
        tries = 0
        rotations = 0
        waited = False
        error: Exception | None = None
        while tries < len(self._genius_clients):
            if self._out_of_time():
                raise ItemBudgetSpent("out of lyrics time in Genius")
            client, wait = self._next_genius()
            if client is None:
                if wait is None:
                    self.warn("No Genius API keys available")
                    raise SourceUnavailable("no valid API key left")
                left = budget_left()
                if (
                    waited
                    or wait > self.MAX_RATE_LIMIT_WAIT
                    or (left is not None and wait >= left)
                ):
                    raise SourceUnavailable(
                        f"paused for another {self._duration(wait)}"
                    )
                # Debug only: every worker thread passes through here, and
                # the cooldown that caused the wait has already been logged.
                self.debug("Genius rate-limited, waiting {:.0f}s", wait)
                time.sleep(wait)
                waited = True
                continue
            attempt += 1
            tries += 1
            try:
                # Serialise access to this client; lyricsgenius wraps a
                # requests.Session that is not safe to share across threads.
                with self._client_lock_for(client):
                    try:
                        result = self._search(client, artist, title)
                    except GeniusBlocked as blocked:
                        if self.proxy_url and blocked.kind != blocked.KEY_QUOTA:
                            # Drop the pooled keep-alive connections, which
                            # are pinned to the refused exit IP, so the next
                            # request opens a new one through the proxy.
                            # Done under the client lock: no other thread
                            # may be mid-request on this session.
                            client._session.close()
                        raise
                self._item_done()
                return result
            except Exception as e:
                if not isinstance(e, GeniusBlocked) and self._out_of_time():
                    # The deadline cut the request: lyricsgenius re-raises
                    # it as a plain Timeout. No fault of this key or exit.
                    raise ItemBudgetSpent(
                        "out of lyrics time in Genius"
                    ) from e
                kind = self._classify_error(e)
                if kind == "fatal":
                    self.warn(
                        "Genius API key invalid (attempt {}): {}",
                        attempt, self._short_error(e),
                    )
                    self._remove_client(client)
                    if not self._genius_clients:
                        raise SourceUnavailable("no valid API key left") from e
                    # The key has left the rotation, so it no longer counts.
                    tries -= 1
                elif kind == "rate_limited":
                    # This key only; the next pick moves this thread to
                    # another key (and so another connection).
                    why = (
                        "has used its daily quota"
                        if getattr(e, "kind", None) == GeniusBlocked.KEY_QUOTA
                        else "is rate-limited"
                    )
                    self._cooldown_client(client, self._cooldown_seconds(e), why)
                elif kind in ("challenge", "ip_ban", "blocked"):
                    # An exit IP was refused. No key is at fault, so don't
                    # spend a try on it, and never rest a key for it.
                    tries -= 1
                    label = {
                        "challenge": "Cloudflare challenge",
                        "ip_ban": "Cloudflare rate-limit ban (1015)",
                    }.get(kind, "block")
                    if self.proxy_url:
                        if probing:
                            # Still refused: not another give-up for the
                            # streaks, the thread is already off Genius.
                            raise SourceUnavailable(
                                f"paused on this thread for another"
                                f" {self._duration(paused)}"
                            ) from e
                        if rotations < self.max_rotations:
                            # That connection was just dropped; retry at once
                            # on a new one, i.e. a new exit IP.
                            rotations += 1
                            self.debug(
                                "{} on this exit ({}), trying another"
                                " ({}/{})",
                                label, e, rotations, self.max_rotations,
                            )
                            continue
                        # Rotations used up: give up on THIS item only. A
                        # challenge or ban belongs to exits, not to Genius as
                        # a whole, so the other threads carry on.
                        self._item_done(e)
                        raise SourceUnavailable(
                            f"{label} on {rotations + 1} exits in a row"
                        ) from e
                    # Unproxied, it is THE IP: pause Genius. A ban says how
                    # long; a challenge does not, and will not clear soon.
                    if kind == "challenge":
                        pause = self.CHALLENGE_PAUSE_SECONDS
                    else:
                        pause = self._cooldown_seconds(e)
                    self._block_all(e, pause, f"{label} on this IP")
                else:
                    # Transient error (network/parse/5xx): try the next key
                    # rather than giving up on the whole item.
                    self.warn(
                        "Error fetching from Genius (attempt {}): {}",
                        attempt, self._short_error(e),
                    )
                    error = e
        if error is not None:
            # Every key failed: an error for the circuit breaker, not a miss.
            raise error
        # Only invalid keys and rate-limited ones were left to try.
        raise SourceUnavailable("every API key failed or is resting")
    @staticmethod
    def _clean_lyrics(lyrics: str) -> str:
        """Remove scraping artifacts that Genius pages may include."""
        if not lyrics:
            return ""
        lines = lyrics.splitlines()
        # Skip a "<Song Title> Lyrics" header line. Match the trailing word
        # only, so a lyric line merely containing "Lyrics" is not dropped.
        if len(lines) > 1 and lines[0].rstrip().endswith("Lyrics"):
            lines = lines[1:]
        # Remove "You might also like" and "Embed" artifacts.
        cleaned = "\n".join(lines)
        cleaned = re.sub(r'You might also like\n+', '', cleaned)
        cleaned = re.sub(r'\n+Embed\s*\n+', '\n', cleaned)
        # The final "Embed" marker has a leading count and no trailing
        # newline, e.g. "...last line42Embed".
        cleaned = re.sub(r'\d*Embed\s*$', '', cleaned)
        # Strip extra whitespace
        cleaned = '\n'.join(line.strip() for line in cleaned.splitlines())
        return cleaned.strip()
class Tekstowo(SearchBackend):
    """Fetch lyrics from Tekstowo.pl."""
    BASE_URL = "https://www.tekstowo.pl"
    SEARCH_URL = f"{BASE_URL}/szukaj,{{}}.html"
    def build_url(self, artist: str, title: str) -> str:
        artistitle = f"{artist.title()} {title.title()}"
        return self.SEARCH_URL.format(quote_plus(unidecode(artistitle)))
    def search(self, artist: str, title: str) -> Iterable[SearchResult]:
        if html := self.get_text(self.build_url(artist, title)):
            soup = self.get_soup(html)
            for tag in soup.select("div[class=flex-group] > a[title*=' - ']"):
                artist, title = str(tag["title"]).split(" - ", 1)
                yield SearchResult(
                    artist, title, f"{self.BASE_URL}{tag['href']}"
                )
        return None
    @classmethod
    def scrape(cls, html: str) -> str | None:
        soup = cls.get_soup(html)
        if lyrics_div := soup.select_one("div.song-text > div.inner-text"):
            return lyrics_div.get_text()
        return None
class Google(SearchBackend):
    """Fetch lyrics from Google search results."""
    SEARCH_URL = "https://www.googleapis.com/customsearch/v1"
    #: Exclude some letras.mus.br pages which do not contain lyrics.
    EXCLUDE_PAGES: ClassVar[list[str]] = [
        "significado.html",
        "traduccion.html",
        "traducao.html",
        "significados.html",
    ]
    #: Regular expression to match noise in the URL title.
    URL_TITLE_NOISE_RE = re.compile(
        r"""
\b
(
      paroles(\ et\ traduction|\ de\ chanson)?
    | letras?(\ de)?
    | liedtexte
    | dainų\ žodžiai
    | original\ song\ full\ text\.
    | official
    | 20[12]\d\ version
    | (absolute\ |az)?lyrics(\ complete)?
    | www\S+
    | \S+\.(com|net|mus\.br)
)
([^\w.]|$)
""",
        re.IGNORECASE | re.VERBOSE,
    )
    #: Split cleaned up URL title into artist and title parts.
    URL_TITLE_PARTS_RE = re.compile(r" +(?:[ :|-]+|par|by) +|, ")
    SOURCE_DIST_FACTOR: ClassVar[dict[str, float]] = {
        "www.azlyrics.com": 0.5,
        "www.songlyrics.com": 0.6,
    }
    ignored_domains: ClassVar[set[str]] = set()
    @classmethod
    def pre_process_html(cls, html: str) -> str:
        """Pre-process the HTML content before scraping."""
        return apply_transforms(
            html,
            [
                super().pre_process_html,
                Html.remove_ads,
                Html.remove_comments,
                Html.merge_paragraphs,
                Html.remove_formatting,
            ],
        )
    def get_text(self, *args, **kwargs) -> str:
        """Handle an error so that we can continue with the next URL."""
        kwargs.setdefault("allow_redirects", False)
        with self.handle_request():
            try:
                return super().get_text(*args, **kwargs)
            except CaptchaError:
                self.ignored_domains.add(urlparse(args[0]).netloc)
                raise
    @staticmethod
    def get_part_dist(artist: str, title: str, part: str) -> float:
        """Return the distance between the given part and the artist and title.
        A number between -1 and 1 is returned, where -1 means the part is
        closer to the artist and 1 means it is closer to the title.
        """
        return string_dist(artist, part) - string_dist(title, part)
    @classmethod
    def make_search_result(
        cls, artist: str, title: str, item: GoogleCustomSearchAPI.Item
    ) -> SearchResult:
        """Parse artist and title from the URL title and return a search result."""
        url_title = (
            # get full title from metatags if available
            item.get("pagemap", {}).get("metatags", [{}])[0].get("og:title")
            # default to the dispolay title
            or item["title"]
        )
        clean_title = cls.URL_TITLE_NOISE_RE.sub("", url_title).strip(" .-|")
        # split it into parts which may be part of the artist or the title
        # `dict.fromkeys` removes duplicates keeping the order
        parts = list(dict.fromkeys(cls.URL_TITLE_PARTS_RE.split(clean_title)))
        if len(parts) == 1:
            part = parts[0]
            if m := re.search(rf"(?i)\W*({re.escape(title)})\W*", part):
                # artist and title may not have a separator
                result_title = m[1]
                result_artist = part.replace(m[0], "")
            else:
                # assume that this is the title
                result_artist, result_title = "", parts[0]
        else:
            # sort parts by their similarity to the artist
            result_artist = min(parts, key=lambda p: string_dist(artist, p))
            result_title = min(parts, key=lambda p: string_dist(title, p))
        return SearchResult(result_artist, result_title, item["link"])
    @cached_property
    def api_key(self) -> str:
        """Google API key, resolved once per run (read on worker threads)."""
        return self.config["google_API_key"].as_str()
    @cached_property
    def engine_id(self) -> str:
        """Search engine ID, resolved once per run (read on worker threads)."""
        return self.config["google_engine_ID"].as_str()
    def warm(self) -> None:
        super().warm()
        _ = self.api_key
        _ = self.engine_id
    def search(self, artist: str, title: str) -> Iterable[SearchResult]:
        params = {
            "key": self.api_key,
            "cx": self.engine_id,
            "q": f"{artist} {title}",
            "siteSearch": "www.musixmatch.com",
            "siteSearchFilter": "e",
            "excludeTerms": ", ".join(self.EXCLUDE_PAGES),
        }
        data: GoogleCustomSearchAPI.Response = self.get_json(
            self.SEARCH_URL, params=params
        )
        for item in data.get("items", []):
            yield self.make_search_result(artist, title, item)
    def get_results(self, *args) -> Iterable[SearchResult]:
        """Try results from preferred sources first."""
        for result in sorted(
            super().get_results(*args),
            key=lambda r: self.SOURCE_DIST_FACTOR.get(r.source, 1),
        ):
            if result.source not in self.ignored_domains:
                yield result
    @classmethod
    def scrape(cls, html: str) -> str | None:
        # Get the longest text element (if any).
        strings = list(cls.get_soup(html).stripped_strings)
        if strings:
            return max(strings, key=len)
        return None
@dataclass
class Translator(LyricsRequestHandler):
    """Translate lyrics text while preserving existing structured metadata."""
    TRANSLATE_URL = "https://api.cognitive.microsofttranslator.com/translate"
    SEPARATOR = " | "
    _log: Logger
    api_key: str
    to_language: str
    from_languages: list[str]
    @classmethod
    def from_config(
        cls,
        log: Logger,
        api_key: str,
        to_language: str,
        from_languages: list[str] | None = None,
    ) -> Translator:
        """Construct a translator with normalized language configuration."""
        return cls(
            log,
            api_key,
            to_language.upper(),
            [x.upper() for x in from_languages or []],
        )
    def get_translations(self, texts: Iterable[str]) -> list[str]:
        """Return translations for the given texts.
        To reduce the translation 'cost', we translate unique texts, and then
        map the translations back to the original texts.
        """
        unique_texts = list(dict.fromkeys(texts))
        text = self.SEPARATOR.join(unique_texts)
        data: list[TranslatorAPI.Response] = self.post_json(
            self.TRANSLATE_URL,
            headers={"Ocp-Apim-Subscription-Key": self.api_key},
            json=[{"text": text}],
            params={"api-version": "3.0", "to": self.to_language},
        )
        translated_text = data[0]["translations"][0]["text"]
        translations = translated_text.split(self.SEPARATOR)
        trans_by_text = dict(zip(unique_texts, translations))
        return [trans_by_text.get(t, "") for t in texts]
    def translate(self, lyrics: Lyrics, old_lyrics: Lyrics) -> Lyrics:
        """Translate the given lyrics to the target language.
        Check old lyrics for existing translations and return them if their
        original text matches the new lyrics. This is to avoid translating
        the same lyrics multiple times.
        If the lyrics are already in the target language or not in any of
        of the source languages (if configured), they are returned as is.
        """
        if (
            lyrics.original_text
        ) == old_lyrics.original_text and old_lyrics.translated:
            self.info("🔵 Translations already exist")
            return old_lyrics
        if (lyrics_language := lyrics.language) == self.to_language:
            self.info(
                "🔵 Lyrics are already in the target language {.to_language}",
                self,
            )
        elif (
            from_lang_config := self.from_languages
        ) and lyrics_language not in from_lang_config:
            self.info(
                "🔵 Configuration {} does not permit translating from {}",
                from_lang_config,
                lyrics_language,
            )
        else:
            with self.handle_request():
                lyrics.translations = self.get_translations(lyrics.text_lines)
                lyrics.translation_language = self.to_language
                self.info("🟢 Translated lyrics to {.to_language}", self)
        return lyrics
class LRCMux(Backend):
    """Fetch lyrics from the lrcmux API."""
    DEFAULT_URL = "https://api.lrcmux.dev"
    @cached_property
    def url(self) -> str:
        base = self.config["lrcmux"]["url"].get(str)
        return f"{base.rstrip('/')}/get"
    @cached_property
    def want_synced(self) -> bool:
        """Whether synced lyrics are preferred, resolved once per run."""
        return self.config["synced"].get(bool)
    @cached_property
    def sources(self) -> list[str]:
        """Upstream sources lrcmux should query, resolved once per run."""
        return self.config["lrcmux"]["sources"].as_str_seq()
    def warm(self) -> None:
        super().warm()
        _ = self.url, self.want_synced, self.sources
    def fetch(
        self, artist: str, title: str, album: str, length: int
    ) -> Lyrics | None:
        """Ask lrcmux, and keep its answer only if it is this song.

        lrcmux resolves the query to a track first (a Deezer search: it
        fixes typos and picks a version) and returns that track's lyrics.
        The ``json`` format says which track it resolved to, which the text
        formats do not, so its artist, title and duration are checked like
        any other source's. It also names the provider (``meta.source``),
        kept for the item log.

        An instrumental answer is kept only for an instrumental version:
        lrcmux passes on an upstream flag that is sometimes wrong (it
        calls Sigur Rós' "Hoppípolla" instrumental), and the marker would
        keep the track out of every later run. Otherwise the next source
        is asked.
        """
        synced = self.want_synced
        sources = self.sources
        params: JSONDict = {
            "artist": artist,
            "title": title,
            "duration": int(length),
            "format": "json",
            "level": "line" if synced else "none",
        }
        if album:
            params["album"] = album
        if sources:
            params["sources"] = ",".join(sources)
        full_url = self.format_url(self.url, params)
        try:
            data = self.get_json(self.url, params=params)
        except HTTPNotFoundError:
            return None
        track = data.get("track") or {}
        meta = data.get("meta") or {}
        r_artist, r_title = track.get("artist"), track.get("title")
        r_length = track.get("duration") or 0
        if why := self.mismatch(artist, title, r_artist, r_title):
            self.debug("Rejected {}", why)
            return None
        if (
            r_length
            and length
            and abs(r_length - length)
            > length * LRCLyrics.DURATION_DIFF_TOLERANCE
        ):
            self.debug(
                "Rejected '{} - {}': {}s long, not {}s",
                r_artist, r_title, r_length, length,
            )
            return None
        provider = (meta.get("source") or {}).get("id") or "?"
        match = f"{r_artist} - {r_title} ({r_length}s) via {provider}"
        text = self._lines_text(data.get("lines") or [], synced).strip()
        if meta.get("instrumental") or is_instrumental_text(text):
            if is_instrumental_version(title):
                return FoundLyrics(
                    INSTRUMENTAL_LYRICS, self.__class__.name, full_url,
                    match=match,
                )
            self.debug("Not trusting lrcmux's instrumental for {}", match)
            return None
        if not text or is_instrumental_version(title):
            return None
        return FoundLyrics(text, self.__class__.name, full_url, match=match)

    @staticmethod
    def _lines_text(lines: list[JSONDict], synced: bool) -> str:
        """The response's lines as plain text, or as LRC when ``synced`` and
        they carry start times. Joined plain lines equal lrcmux's own
        ``txt`` format (checked 2026-10-01)."""
        if not (synced and any("start" in line for line in lines)):
            return "\n".join(line.get("text") or "" for line in lines)
        out = []
        for line in lines:
            text = line.get("text") or ""
            if (start := line.get("start")) is None:
                out.append(text)
                continue
            minutes, centis = divmod(int(start) // 10, 6000)
            seconds, centis = divmod(centis, 100)
            out.append(f"[{minutes:02d}:{seconds:02d}.{centis:02d}] {text}")
        return "\n".join(map(str.rstrip, out))
@dataclass
class RestFiles:
    # The content for the base index.rst generated in ReST mode.
    REST_INDEX_TEMPLATE = textwrap.dedent("""
        Lyrics
        ======
        * :ref:`Song index <genindex>`
        * :ref:`search`
        Artist index:
        .. toctree::
           :maxdepth: 1
           :glob:
           artists/*
        """).strip()
    # The content for the base conf.py generated.
    REST_CONF_TEMPLATE = textwrap.dedent("""
        master_doc = "index"
        project = "Lyrics"
        copyright = "none"
        author = "Various Authors"
        latex_documents = [
            (master_doc, "Lyrics.tex", project, author, "manual"),
        ]
        epub_exclude_files = ["search.html"]
        epub_tocdepth = 1
        epub_tocdup = False
        """).strip()
    directory: Path
    @cached_property
    def artists_dir(self) -> Path:
        dir = self.directory / "artists"
        dir.mkdir(parents=True, exist_ok=True)
        return dir
    def write_indexes(self) -> None:
        """Write conf.py and index.rst files necessary for Sphinx
        We write minimal configurations that are necessary for Sphinx
        to operate. We do not overwrite existing files so that
        customizations are respected."""
        index_file = self.directory / "index.rst"
        if not index_file.exists():
            index_file.write_text(self.REST_INDEX_TEMPLATE)
        conf_file = self.directory / "conf.py"
        if not conf_file.exists():
            conf_file.write_text(self.REST_CONF_TEMPLATE)
    def write_artist(self, artist: str, items: Iterable[Item]) -> None:
        parts = [
            f"{artist}\n{'=' * len(artist)}",
            ".. contents::\n   :local:",
        ]
        for album, items in groupby(items, key=lambda i: i.album):
            parts.append(f"{album}\n{'-' * len(album)}")
            parts.extend(
                part
                for i in items
                if (title := f":index:`{i.title.strip()}`")
                for part in (
                    f"{title}\n{'~' * len(title)}",
                    textwrap.indent(i.lyrics, "| "),
                )
            )
        file = self.artists_dir / f"{slug(artist)}.rst"
        file.write_text("\n\n".join(parts).strip())
    def write(self, items: list[Item]) -> None:
        self.directory.mkdir(exist_ok=True, parents=True)
        self.write_indexes()
        items.sort(key=lambda i: i.albumartist)
        for artist, artist_items in groupby(items, key=lambda i: i.albumartist):
            self.write_artist(artist.strip(), artist_items)
        d = self.directory
        text = f"""
        ReST files generated. to build, use one of:
          sphinx-build -b html  {d} {d / "html"}
          sphinx-build -b epub  {d} {d / "epub"}
          sphinx-build -b latex {d} {d / "latex"} && make -C {d / "latex"} all-pdf
        """
        ui.print_(textwrap.dedent(text))
BACKEND_BY_NAME = {
    b.name: b for b in [LRCLib, Google, Genius, Tekstowo, MusiXmatch, LRCMux]
}
#: Header of the ``--log-file`` TSV. ``status`` is one of found,
#: instrumental, not_found (every source answered: none has lyrics), failed
#: (not found while some source errored, ran out of time, was cooling down
#: or could not be asked (paused, no usable key), so it is unconfirmed;
#: found but the tag write failed; or any other error on that item),
#: rewritten (an earlier failed tag write retried from the stored lyrics,
#: by ``-w``), present (already had lyrics) or kept_synced (has synced
#: lyrics: skipped by --keep-synced, or, with a source named, found unsynced
#: ones that ``synced: yes`` did not store). ``source`` and ``url`` are
#: empty unless a source answered; ``detail`` says why, and when a source
#: answered, what it matched ("matched <artist> - <title> (<length>s)",
#: plus "via <provider>" for lrcmux), to audit against the item's own
#: tags. URL credentials are masked and each entry is capped at
#: LOG_DETAIL_MAX characters.
LOG_FILE_COLUMNS = [
    "time", "status", "source", "item_id", "path", "url", "detail",
]
#: Longest one ``detail`` entry may be: an error can carry a whole body.
LOG_DETAIL_MAX = 300
_URL_CREDENTIALS = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/\s@]+@", re.I)
def log_detail(text: str) -> str:
    """``text`` fit for the log: URL credentials masked, length capped."""
    text = _URL_CREDENTIALS.sub(r"\1***@", text)
    if len(text) > LOG_DETAIL_MAX:
        text = text[: LOG_DETAIL_MAX - 1] + "…"
    return text
def result_status(
    found: Lyrics | None, problems: list[str], kept: bool
) -> tuple[str, list[str]]:
    """The log status and detail of a fetch ``_apply_lyrics`` handled.

    ``problems`` is what it was given, plus any tag write failure; ``kept``
    its second result.
    """
    if problems:
        return "failed", problems
    if kept:
        return "kept_synced", ["found unsynced lyrics; kept the synced ones"]
    if not found:
        return "not_found", []
    if getattr(found, "instrumental", False):
        return "instrumental", []
    return "found", []
class CommitBatch:
    """One SQLite transaction across several items' stores, so a busy run
    commits about once per ``interval`` seconds instead of once per item.

    Every result is applied on the main thread, so its per-item cost caps
    the whole run, and a commit is most of it: on the dev box's SSD (a
    300k-item library) ``item.store()`` took 9.2ms with its own commit and
    1.8ms inside a batch. A spinning disk's fsyncs cost more.

    beets holds its database lock for the whole transaction, so the caller
    commits before it blocks waiting for results, and a batch stays open
    no longer than ``interval`` while results keep coming. A crash loses
    the uncommitted items' stores; their lyrics are still empty in the
    library, so the next run fetches them again.
    """

    def __init__(self, lib: Library, interval: float) -> None:
        self._lib = lib
        self._interval = interval
        self._tx = None
        self._opened = 0.0

    def begin(self) -> None:
        """Open a batch, unless one is open."""
        if self._tx is None:
            tx = self._lib.transaction()
            tx.__enter__()
            self._tx, self._opened = tx, time.monotonic()

    def tick(self) -> None:
        """Commit if the open batch is ``interval`` old."""
        if (
            self._tx is not None
            and time.monotonic() - self._opened >= self._interval
        ):
            self.commit()

    def commit(self) -> None:
        if (tx := self._tx) is not None:
            self._tx = None
            tx.__exit__(None, None, None)


def write_media(path: bytes, tags: dict[str, Any], id3v23: bool) -> None:
    """The file half of ``Item.write`` (beets 2.14.1): open, update, save.

    Touches no database and no plugin, so :class:`TagWriter` runs it on its
    pool.
    """
    try:
        mediafile = MediaFile(syspath(path), id3v23=id3v23)
    except UnreadableFileError as exc:
        raise ReadError(path, exc)
    mediafile.update(tags)
    try:
        mediafile.save()
    except UnreadableFileError as exc:
        raise WriteError(path, exc)


class TagWriter:
    """``Item.write`` split so the file work runs on a pool of threads.

    Writing a file was half of a threaded ``beet lyrics``'s main thread
    (measured 2026-10-06: mutagen reads the whole tag, then moves the audio
    when the lyrics outgrow the tag's padding). Files are independent, and
    mutagen's file I/O runs outside the GIL.

    What stays on the main thread is building the tags and the
    ``write``/``after_write`` events (``zero`` edits the tags there). The
    tags are ``Item.write``'s ``dict(item)`` filtered to ``_media_fields``,
    read straight from those fields: they are all the item's own, and
    ``dict(item)`` would also query the album for its keys.
    """

    def __init__(self, workers: int) -> None:
        self._pool = ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="lyrics-write"
        )

    def submit(self, item: Item, tags: dict[str, Any]) -> Future:
        """Start writing ``item`` to its file; call :meth:`finish` after."""
        path = item.path
        id3v23 = beets.config["id3v23"].get(bool)
        item_tags = {
            k: item[k] for k in item._media_fields
        }
        item_tags.update(tags)
        plugins.send("write", item=item, path=path, tags=item_tags)
        return self._pool.submit(write_media, path, item_tags, id3v23)

    @staticmethod
    def finish(item: Item, future: Future) -> None:
        """Raise what the write raised, or do ``Item.write``'s epilogue."""
        future.result()
        item.mtime = item.current_mtime()
        plugins.send("after_write", item=item, path=item.path)

    def shutdown(self) -> None:
        """Let started writes finish (never cut a file off mid-write)."""
        self._pool.shutdown(wait=True, cancel_futures=True)


class ItemLog:
    """Appends one TSV row per item ``beet lyrics``, or an import, handles.

    Written from the command's main thread only, so threaded runs need no
    lock. Line-buffered, so a crash loses at most the row being written.
    ``lead`` starts every row's detail, e.g. "at import".
    """
    def __init__(self, path: Path, lead: Iterable[str] = ()) -> None:
        self._lead = list(lead)
        self._fh = open(path, "a", encoding="utf-8", buffering=1)
        if self._fh.tell() == 0:
            self._fh.write("\t".join(LOG_FILE_COLUMNS) + "\n")
    def write(
        self,
        item: Item,
        status: str,
        lyrics: Lyrics | None = None,
        detail: Iterable[str] = (),
    ) -> None:
        if match := getattr(lyrics, "match", ""):
            detail = [f"matched {match}", *detail]
        detail = [*self._lead, *detail]
        fields = [
            datetime.now().astimezone().isoformat(timespec="seconds"),
            status,
            (lyrics and lyrics.backend) or "",
            str(item.id),
            displayable_path(item.path),
            (lyrics and lyrics.url) or "",
            "; ".join(log_detail(d) for d in detail),
        ]
        self._fh.write(
            "\t".join(re.sub(r"[\t\r\n]", " ", f) for f in fields) + "\n"
        )
    def close(self) -> None:
        self._fh.close()
class LyricsPlugin(LyricsRequestHandler, plugins.BeetsPlugin):
    #: Number of consecutive errors after which a backend is put on cooldown.
    #: 3, not 5: a source that accepts connections and never answers costs
    #: ~44s per request, so five items' worth of that is minutes of an import
    #: Soularr kills at 900s. Three strikes parks it in about a minute.
    BACKEND_ERROR_THRESHOLD: ClassVar[int] = 3
    #: How long (seconds) a failing backend is skipped before retrying it.
    BACKEND_COOLDOWN_SECONDS: ClassVar[float] = 300.0
    #: ``beet lyrics`` logs its progress every this many items.
    PROGRESS_EVERY: ClassVar[int] = 50
    #: Longest a threaded ``beet lyrics`` keeps a batch of stores
    #: uncommitted while results keep coming (see :class:`CommitBatch`).
    COMMIT_INTERVAL: ClassVar[float] = 1.0
    #: A threaded ``beet lyrics`` loads items this many at a time.
    LOAD_CHUNK: ClassVar[int] = 500
    #: Threads a threaded ``beet lyrics -w`` writes tags to files on.
    WRITE_THREADS: ClassVar[int] = 4
    #: Pages of WAL a ``beet lyrics`` run lets grow before checkpointing
    #: (see :meth:`_relax_commit_sync`).
    WAL_AUTOCHECKPOINT: ClassVar[int] = 10000
    item_types: ClassVar[dict[str, types.Type]] = {
        "lyrics_url": types.STRING,
        "lyrics_instrumental": types.BOOLEAN,
        "lyrics_backend": types.STRING,
        "lyrics_language": types.STRING,
        "lyrics_translation_language": types.STRING,
        #: Set while the lyrics are stored but writing them to the file's
        #: tags failed; `beet lyrics -w` retries the write and clears it.
        "lyrics_write_failed": types.BOOLEAN,
    }
    @cached_property
    def per_item_timeout(self) -> float:
        """``per_item_timeout``: seconds one track may spend on lyrics."""
        return max(self.config["per_item_timeout"].as_number(), 0.0)

    @cached_property
    def want_synced(self) -> bool:
        """``synced``, read once: worker threads use it."""
        return self.config["synced"].get(bool)

    @cached_property
    def backends(self) -> list[Backend]:
        user_sources = self.config["sources"].as_str_seq()
        if unknown := [
            s for s in user_sources if s != "*" and s not in BACKEND_BY_NAME
        ]:
            self.warn(
                "Ignoring unknown lyrics source(s) {}; known: {}",
                ", ".join(unknown), ", ".join(BACKEND_BY_NAME),
            )
        chosen = sanitize_choices(user_sources, BACKEND_BY_NAME)
        if "google" in chosen and not self.config["google_API_key"].get():
            self.warn("Disabling Google source: no API key configured.")
            chosen.remove("google")
        if "genius" in chosen and (
            not self.config["genius_api_key"].get()
            and not self.config["genius_api_keys_file"].get()
        ):
            self.warn("Disabling Genius source: no API key configured.")
            chosen.remove("genius")
        return [BACKEND_BY_NAME[c](self.config, self._log) for c in chosen]
    @cached_property
    def translator(self) -> Translator | None:
        config = self.config["translate"]
        if config["api_key"].get() and config["to_language"].get():
            return Translator.from_config(self._log, **config.flatten())
        return None
    def __init__(self) -> None:
        super().__init__()
        #: Circuit breaker state: consecutive error counts and cooldown
        #: deadlines per backend name, guarded by a lock for threaded runs.
        self._backend_errors: dict[str, int] = {}
        self._backend_cooldown_until: dict[str, float] = {}
        self._health_lock = threading.Lock()
        #: The end of the last every-source cooldown announced, so the
        #: threads waiting it out log it once (see _wait_for_a_source).
        self._announced_resume = 0.0
        #: Per-thread deadline for the item being fetched (see item_budget).
        #: The module's, so the backends' requests and Genius's retry loop
        #: are held to it too.
        self._item = _TRACK
        self.config.add(
            {
                "auto": True,
                "auto_ignore": None,
                "translate": {
                    "api_key": None,
                    "from_languages": [],
                    "to_language": None,
                },
                "dist_thresh": 0.11,
                "google_API_key": None,
                "google_engine_ID": "009217259823014548361:lndtuqkycfu",
                "genius_api_key": None,
                "genius_api_keys_file": None,
                "genius_proxy": None,
                # See Genius.MAX_PROXY_ROTATIONS / MIN_REQUEST_INTERVAL.
                "genius_rotations": Genius.MAX_PROXY_ROTATIONS,
                "genius_min_interval": Genius.MIN_REQUEST_INTERVAL,
                # Seconds one track may spend fetching lyrics across every
                # source and search candidate (0 disables). See item_budget.
                "per_item_timeout": 30.0,
                "proxy": None,
                # Hosts asked directly even with `proxy` set, e.g.
                # [lrclib.net]: it limits no IP, and direct is faster. Not
                # Genius, which has `genius_proxy`. See no_proxy_hosts.
                "no_proxy": [],
                "lrclib": {"url": LRCLib.DEFAULT_URL},
                "lrcmux": {"url": LRCMux.DEFAULT_URL, "sources": []},
                "fallback": None,
                "force": False,
                # `beet lyrics --missing-only`: see its help.
                "missing_only": False,
                # `beet lyrics` waits while ANY source is cooling down or
                # paused, not only while all are (see _wait_for_a_source).
                "wait_for_every_source": False,
                "keep_synced": False,
                # With `synced`, found unsynced lyrics normally never replace
                # synced ones (logged `kept_synced`). `replace_synced` lets the
                # found text win: for a forced re-tag where the stored synced
                # lyrics may be wrong (another mix's, from the stock plugin).
                "replace_synced": False,
                "local": False,
                "print": False,
                "rest_directory": None,
                "synced": False,
                # Defaults for `beet lyrics --threads` / `--skip-file` /
                # `--log-file` / `--error-log`. Of them only `log_file`
                # affects fetching at import, which is per item.
                "threads": 1,
                "skip_file": None,
                "log_file": None,
                "error_log": None,
                # Musixmatch and Tekstowo are disabled by default as they
                # currently block requests with the beets user agent.
                "sources": [
                    n
                    for n in BACKEND_BY_NAME
                    if n not in {"musixmatch", "tekstowo"}
                ],
            }
        )
        self.config["translate"]["api_key"].redact = True
        self.config["google_API_key"].redact = True
        self.config["google_engine_ID"].redact = True
        self.config["genius_api_key"].redact = True
        # May carry proxy credentials (http://user:pass@host:port).
        self.config["genius_proxy"].redact = True
        self.config["proxy"].redact = True
        # Read before any backend builds its session (see create_session).
        LyricsSession.proxy_url = self.config["proxy"].get() or None
        LyricsSession.no_proxy = no_proxy_hosts(
            self.config["no_proxy"].as_str_seq()
        )
        if LyricsSession.proxy_url:
            self.info(
                "Routing lyrics requests through proxy {}",
                Genius._mask_proxy(LyricsSession.proxy_url),
            )
            if LyricsSession.no_proxy:
                self.info(
                    "Asking {} directly (no_proxy)",
                    ", ".join(LyricsSession.no_proxy),
                )
        if self.config["auto"]:
            self.import_stages = [self.imported]
    def commands(self) -> list[ui.Subcommand]:
        cmd = ui.Subcommand("lyrics", help="fetch song lyrics")
        cmd.parser.add_option(
            "-p",
            "--print",
            action="store_true",
            default=self.config["print"].get(),
            help="print lyrics to console",
        )
        cmd.parser.add_option(
            "-r",
            "--write-rest",
            dest="rest_directory",
            action="store",
            default=self.config["rest_directory"].get(Optional(str)),
            metavar="dir",
            help="write lyrics to given directory as ReST files",
        )
        cmd.parser.add_option(
            "-f",
            "--force",
            action="store_true",
            default=self.config["force"].get(),
            help="always re-download lyrics",
        )
        cmd.parser.add_option(
            "--missing-only",
            dest="missing_only",
            action="store_true",
            default=self.config["missing_only"].get(bool),
            help="with a query: only the matched items without lyrics (and,"
                 " with -w, those owing a tag write), as with no query; the"
                 " rest are not logged 'present'",
        )
        cmd.parser.add_option(
            "--keep-synced",
            action="store_true",
            default=self.config["keep_synced"].get(),
            help="skip items that already have synced lyrics",
        )
        cmd.parser.add_option(
            "--no-keep-synced",
            action="store_false",
            dest="keep_synced",
            default=self.config["keep_synced"].get(),
            help="do not skip items that already have synced lyrics",
        )
        cmd.parser.add_option(
            "-l",
            "--local",
            action="store_true",
            default=self.config["local"].get(),
            help="do not fetch missing lyrics",
        )
        cmd.parser.add_option(
            "-w",
            "--write",
            action="store_true",
            default=False,
            help="write lyrics to audio file tags",
        )
        cmd.parser.add_option(
            "-s",
            "--skip-file",
            dest="skip_file",
            action="store",
            default=self.config["skip_file"].get(Optional(str)),
            metavar="path",
            help="file to track items no source has lyrics for (not ones "
                 "that failed); skips them on subsequent runs. '' ignores "
                 "a configured lyrics.skip_file for this run",
        )
        cmd.parser.add_option(
            "--reset-skips",
            dest="reset_skips",
            action="store_true",
            default=False,
            help="clear the skip file and retry all items",
        )
        cmd.parser.add_option(
            "-t",
            "--threads",
            dest="threads",
            type="int",
            action="store",
            default=self.config["threads"].get(int),
            metavar="N",
            help="number of parallel fetch threads (default: lyrics.threads,"
                 " else 1)",
        )
        cmd.parser.add_option(
            "-e",
            "--error-log",
            dest="error_log",
            action="store",
            default=self.config["error_log"].get(Optional(str)),
            metavar="path",
            help="log files that fail tag writing to this file (default:"
                 " lyrics.error_log)",
        )
        cmd.parser.add_option(
            "--log-file",
            dest="log_file",
            action="store",
            default=self.config["log_file"].get(Optional(str)),
            metavar="path",
            help="append one tab-separated line per item to this file: "
                 "found or not, and the source (default: lyrics.log_file)",
        )
        def func(lib: Library, opts: LyricsCLIOpts, args: list[str]) -> None:
            # The "write to files" option corresponds to the
            # import_write config value.
            self.config.set(vars(opts))
            write = opts.write or ui.should_write()

            if self.config["local"]:
                # Do not fetch anything: only print/export lyrics that are
                # already in the library.
                local_items: list[Item] = []
                for item in lib.items(args):
                    if item.lyrics:
                        if opts.print:
                            ui.print_(item.lyrics)
                        if opts.rest_directory:
                            local_items.append(item)
                if opts.rest_directory and local_items:
                    RestFiles(
                        Path(opts.rest_directory).expanduser()
                    ).write(local_items)
                return

            self._relax_commit_sync(lib)
            if not self.backends:
                # Every item would be "not_found" and go to the skip file.
                raise ui.UserError(
                    "lyrics: no usable source in lyrics.sources"
                    f" ({', '.join(self.config['sources'].as_str_seq())})"
                )
            self._warm_backends()

            def path_opt(value: str | None) -> Path | None:
                return Path(value).expanduser() if value else None

            # Load or reset the skip file.
            skip_ids: set[int] = set()
            skip_path = path_opt(opts.skip_file)
            if opts.reset_skips and not skip_path:
                self.warn("--reset-skips has no effect without --skip-file")
            if skip_path:
                if opts.reset_skips:
                    skip_path.unlink(missing_ok=True)
                    self.info("Cleared skip file: {}", skip_path)
                elif skip_path.exists():
                    with open(skip_path, encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if line.isdigit():
                                skip_ids.add(int(line))
                    self.info(
                        "Loaded {} skipped items from {}",
                        len(skip_ids), skip_path,
                    )

            # Open skip file for appending new failures. Line-buffered so a
            # crash loses at most the entry currently being written.
            skip_fh = (
                open(skip_path, "a", encoding="utf-8", buffering=1)
                if skip_path
                else None
            )

            # Set up error log for write failures.
            error_log_path = path_opt(opts.error_log)
            if error_log_path:
                self._write_error_fh = open(
                    error_log_path, "a", encoding="utf-8"
                )
                self.info("Logging write errors to {}", error_log_path)
            else:
                self._write_error_fh = None

            log_path = path_opt(opts.log_file)
            item_log = ItemLog(log_path) if log_path else None
            if item_log:
                self.info("Logging each item to {}", log_path)

            def log_item(
                item: Item, status: str, lyrics=None, problems=()
            ) -> None:
                if item_log:
                    item_log.write(item, status, lyrics, problems)

            def owed_where() -> str:
                """The items without lyrics, and with -w the items whose
                last tag write failed: their lyrics are stored, the file
                lacks them."""
                pending = (
                    " OR id IN (SELECT entity_id FROM item_attributes"
                    " WHERE key = 'lyrics_write_failed')"
                    if write else ""
                )
                return "(lyrics IS NULL OR lyrics = ''" + pending + ")"

            def owed_ids_sql(order: bool) -> str:
                return (
                    "SELECT id FROM items WHERE " + owed_where()
                    + (" ORDER BY albumartist, album, disc, track"
                       if order else "")
                )

            # Get item IDs without constructing full Item objects.
            clause = item_query_clause(args) if args else None
            if clause is not None:
                # Ids only, in one SELECT (item_query_clause: beets' own
                # fetch of a backfill partition took 4.2 GB). Through
                # beets' connection, which has the SQL functions a query
                # clause may call (regexp).
                where, subvals = clause
                if opts.missing_only:
                    # Only what the query matches AND is owed, as with no
                    # query: a query over a big id range would otherwise log
                    # every item that has lyrics "present", on every run.
                    where = f"({where}) AND {owed_where()}"
                with lib.transaction() as tx:
                    rows = tx.query(
                        f"SELECT id FROM items WHERE {where}"
                        f" ORDER BY {ITEM_ORDER}",
                        subvals,
                    )
                item_ids = [r[0] for r in rows]
            elif args:
                # A query SQL alone cannot answer (a flexible attribute, an
                # album field): beets matches it, holding every match.
                item_ids = [item.id for item in lib.items(args)]
                gc.collect()
                if opts.missing_only:
                    conn = sqlite3.connect(os.fsdecode(lib.path))
                    try:
                        owed = {r[0] for r in conn.execute(owed_ids_sql(False))}
                    finally:
                        conn.close()
                    item_ids = [i for i in item_ids if i in owed]
            else:
                conn = sqlite3.connect(os.fsdecode(lib.path))
                try:
                    if opts.force:
                        sql = "SELECT id FROM items ORDER BY albumartist, album, disc, track"
                    else:
                        sql = owed_ids_sql(True)
                    item_ids = [r[0] for r in conn.execute(sql)]
                finally:
                    conn.close()

            # Filter out previously skipped items.
            if skip_ids:
                before = len(item_ids)
                item_ids = [i for i in item_ids if i not in skip_ids]
                self.info(
                    "Skipping {} items no source had lyrics for (skip file),"
                    " {} remaining",
                    before - len(item_ids), len(item_ids),
                )

            num_threads = max(1, opts.threads)
            total_items = len(item_ids)
            force = self.config["force"].get(bool)
            keep_synced = self.config["keep_synced"].get(bool)
            rest_items: list[Item] = []
            #: Set on the way out, to end any wait for a source.
            stop = threading.Event()
            started = time.monotonic()
            next_report = 0

            def progress(processed: int, found: int) -> None:
                """Log progress every ``PROGRESS_EVERY`` items, with the
                rate so far and the time the rest would take at it."""
                nonlocal next_report
                if processed < next_report:
                    return
                every = self.PROGRESS_EVERY
                next_report = processed - processed % every + every
                if processed < every:
                    return
                rate = processed / max(time.monotonic() - started, 1e-6)
                left = (total_items - processed) / rate
                self.info(
                    "Progress: {}/{} processed, {} found, {:.1f}/s,"
                    " ~{} left",
                    processed, total_items, found, rate,
                    human_duration(left),
                )

            def handle_result(
                item: Item,
                new_lyrics: Lyrics | None,
                label,
                problems: list[str],
                writer=None,
            ) -> Callable[[], bool]:
                """Store a fetched result; return the step that emits its
                log/skip/print/rest output, which ``writer``'s caller runs
                once the tag write it was handed is done."""
                # Source problems only matter when nothing was found; a tag
                # write problem (added below) matters either way.
                problems = [] if new_lyrics else list(problems)
                had_lyrics, kept = self._apply_lyrics(
                    item, new_lyrics, write, label, problems, writer
                )

                def finish() -> bool:
                    status, detail = result_status(new_lyrics, problems, kept)
                    log_item(item, status, new_lyrics, detail)
                    # Only a confirmed miss is skipped next run: a failed
                    # item may have lyrics a source could not return.
                    if status == "not_found" and not had_lyrics and skip_fh:
                        skip_fh.write(f"{item.id}\n")
                    if had_lyrics and opts.print:
                        ui.print_(item.lyrics)
                    if opts.rest_directory and had_lyrics:
                        rest_items.append(item)
                    return had_lyrics

                return finish

            def settled(item: Item) -> bool:
                """Handle an item that needs no fetch; True if it was one."""
                if (
                    write
                    and not force
                    and item.lyrics
                    and item.get("lyrics_write_failed", with_album=False)
                ):
                    problems: list[str] = []
                    self._retry_tag_write(item, problems)
                    if problems:
                        log_item(item, "failed", Lyrics.from_item(item),
                                 problems)
                    else:
                        self.info("🟢 Wrote stored lyrics to {}", item)
                        log_item(item, "rewritten", Lyrics.from_item(item))
                    return True
                if not force and item.lyrics:
                    self.info("🔵 Lyrics already present: {}", item)
                    log_item(item, "present")
                    return True
                if keep_synced and has_synced_text(item.lyrics):
                    self.info("🔵 Keeping synced lyrics: {}", item)
                    log_item(item, "kept_synced")
                    return True
                return False

            def item_error(item: Item, exc: Exception, found=None) -> None:
                """One item broke: log it as failed and carry on."""
                self.warn("Failed on {}: {}", item, exc)
                log_item(item, "failed", found, [f"error: {exc}"])

            try:
                if num_threads == 1:
                    # Sequential path.
                    total_processed = 0
                    total_found = 0
                    for item_id in item_ids:
                        total_processed += 1
                        item = lib.get_item(item_id)
                        if item is None:
                            continue
                        new_lyrics = None
                        try:
                            if settled(item):
                                continue
                            self._wait_for_a_source(stop)
                            new_lyrics, problems = self.find_lyrics_noting(
                                item
                            )
                            if new_lyrics:
                                total_found += 1
                            handle_result(item, new_lyrics, item, problems)()
                        except Exception as exc:
                            item_error(item, exc, new_lyrics)
                        progress(total_processed, total_found)
                else:
                    # Parallel path: fetch lyrics in worker threads, apply
                    # results on the main thread. Search data is extracted
                    # lazily and the pool is kept topped up so a slow item
                    # never stalls the others.
                    max_inflight = num_threads * 4
                    self.info(
                        "Using {} threads to process {} items",
                        num_threads, total_items,
                    )

                    total_processed = 0
                    total_found = 0

                    def fetch_worker(work):
                        """Fetch lyrics using pre-extracted search data."""
                        (item_id, candidates, album, length, item_str,
                         title) = work
                        problems: list[str] = []
                        try:
                            self._wait_for_a_source(stop)
                            with self.item_budget() as problems, (
                                track_title(title)
                            ):
                                for artist, title in candidates:
                                    if lyrics := self.get_lyrics(
                                        artist, title, album, length
                                    ):
                                        return (item_id, lyrics, item_str,
                                                problems)
                        except Exception as exc:
                            self.warn("Failed on {}: {}", item_str, exc)
                            problems = [*problems, f"error: {exc}"]
                        return item_id, None, item_str, problems

                    #: Items loaded for the work in flight, by id, so the
                    #: result is applied without loading the item again.
                    held: dict[int, Item] = {}

                    # ``str(item)`` renders ``format_item`` through a mapping
                    # that lists the album's keys first: a query per item,
                    # 54% of the main thread (measured 2026-10-06). Under
                    # beets' default format only the item's own fields are
                    # read (they win over the album's outside paths).
                    if (beets.config["format_item"].get(str)
                            == "$artist - $album - $title"):
                        def label(item: Item) -> str:
                            return f"{item.artist} - {item.album} - {item.title}"
                    else:
                        label = str

                    def load_items():
                        """``(id, item or None)`` in ``item_ids`` order, one
                        query per ``LOAD_CHUNK`` ids instead of one each."""
                        step = self.LOAD_CHUNK
                        for start in range(0, len(item_ids), step):
                            chunk = item_ids[start:start + step]
                            loaded = {
                                i.id: i
                                for i in lib.items(InQuery("id", chunk))
                            }
                            for item_id in chunk:
                                yield item_id, loaded.pop(item_id, None)

                    def iter_work():
                        """Yield work tuples, skipping items already done."""
                        nonlocal total_processed
                        for item_id, item in load_items():
                            if item is None:
                                total_processed += 1
                                continue
                            try:
                                if settled(item):
                                    total_processed += 1
                                    del item
                                    continue
                                work = (
                                    item_id,
                                    list(
                                        unique_search_candidates(
                                            search_pairs(item)
                                        )
                                    ),
                                    item.album,
                                    round(item.length),
                                    label(item),
                                    # For the mix check (track_title).
                                    item.title,
                                )
                            except Exception as exc:
                                item_error(item, exc)
                                total_processed += 1
                                del item
                                continue
                            held[item_id] = item
                            del item
                            yield work

                    def current(item: Item) -> Item | None:
                        """``item`` as the library has it now, or None if
                        it is gone. It was loaded before its fetch, and
                        another process may have changed it since: its tags
                        are about to be written. Only then is it loaded
                        again; the check is one primary-key read."""
                        with lib.transaction() as tx:
                            rows = tx.query(
                                "SELECT mtime FROM items WHERE id = ?",
                                (item.id,),
                            )
                        if not rows:
                            return None
                        if rows[0][0] != item.mtime:
                            return lib.get_item(item.id)
                        return item

                    work_iter = iter_work()
                    executor = ThreadPoolExecutor(max_workers=num_threads)
                    tag_writer = (
                        TagWriter(self.WRITE_THREADS) if write else None
                    )
                    max_writes = self.WRITE_THREADS * 4
                    #: Tag writes in flight: future -> (item, found lyrics,
                    #: its problems, the step that finishes its result).
                    writes: dict[Future, tuple] = {}
                    batch = CommitBatch(lib, self.COMMIT_INTERVAL)
                    #: Work taken from ``work_iter`` but not yet submitted.
                    ready: deque = deque()
                    drained = False
                    try:
                        inflight = {
                            executor.submit(fetch_worker, w)
                            for w in itertools.islice(
                                work_iter, max_inflight
                            )
                        }
                        while inflight or writes:
                            # Take no more results while the writers are a
                            # full queue behind: held items pile up.
                            waiting = (
                                set(writes)
                                if len(writes) >= max_writes or not inflight
                                else inflight | set(writes)
                            )
                            if not any(f.done() for f in waiting):
                                # Never hold the database while waiting.
                                batch.commit()
                            done, _ = wait(
                                waiting, return_when=FIRST_COMPLETED
                            )
                            for future in done:
                                batch.begin()
                                if future in writes:
                                    item, new_lyrics, problems, finish = (
                                        writes.pop(future)
                                    )
                                    try:
                                        try:
                                            TagWriter.finish(item, future)
                                        except Exception as exc:
                                            self._write_failed(
                                                item, exc, problems
                                            )
                                        else:
                                            self._write_done(item)
                                        finish()
                                    except Exception as exc:
                                        item_error(item, exc, new_lyrics)
                                    batch.tick()
                                    continue

                                inflight.discard(future)
                                item_id, new_lyrics, item_str, problems = (
                                    future.result()
                                )
                                total_processed += 1
                                if new_lyrics:
                                    total_found += 1
                                item = held.pop(item_id, None)
                                if item is not None:
                                    item = current(item)
                                if item is None:
                                    self.warn(
                                        "Item {} disappeared from library",
                                        item_id,
                                    )
                                else:
                                    handed: list[tuple] = []

                                    def writer(item, sylt, problems):
                                        handed.append((item, problems,
                                                       tag_writer.submit(
                                                           item,
                                                           {"synced_lyrics":
                                                            sylt})))

                                    try:
                                        finish = handle_result(
                                            item, new_lyrics, item_str,
                                            problems,
                                            writer if tag_writer else None,
                                        )
                                        if handed:
                                            (w_item, w_problems, w_future), = (
                                                handed
                                            )
                                            writes[w_future] = (
                                                w_item, new_lyrics,
                                                w_problems, finish,
                                            )
                                        else:
                                            finish()
                                    except Exception as exc:
                                        item_error(item, exc, new_lyrics)

                                # Keep the pool topped up. Taking work
                                # loads items and handles the ones already
                                # done, seconds on a big library, so it
                                # happens outside a batch: one held the
                                # write lock past a concurrent import's
                                # busy timeout.
                                if not ready and not drained:
                                    batch.commit()
                                    ready.extend(itertools.islice(
                                        work_iter, max_inflight
                                    ))
                                    drained = not ready
                                if ready:
                                    inflight.add(executor.submit(
                                        fetch_worker, ready.popleft()
                                    ))

                                progress(total_processed, total_found)
                                batch.tick()
                    finally:
                        # Workers waiting out a cooldown would hold the
                        # shutdown below for its rest.
                        stop.set()
                        batch.commit()
                        # cancel_futures so an interrupt (Ctrl-C) does not
                        # wait for the whole queued backlog (up to
                        # ``max_inflight`` items) to be fetched first.
                        executor.shutdown(wait=True, cancel_futures=True)
                        # Writes still queued are cancelled; their items
                        # stay stored owing the write (lyrics_write_failed),
                        # so the next -w run writes them.
                        if tag_writer:
                            tag_writer.shutdown()
            finally:
                if skip_fh:
                    skip_fh.close()
                if item_log:
                    item_log.close()
                if self._write_error_fh:
                    self._write_error_fh.close()
                    self._write_error_fh = None

            if rest_items:
                RestFiles(
                    Path(opts.rest_directory).expanduser()
                ).write(rest_items)
        cmd.func = func
        return [cmd]
    def imported(self, _, task: ImportTask) -> None:
        """Import hook for fetching lyrics automatically.

        Logs each track to ``lyrics.log_file``, when set, as ``beet lyrics``
        does, its detail starting "at import". The skip file and error log
        stay ``beet lyrics``'s: an import writes no tags here.
        """
        if query_str := self.config["auto_ignore"].get():
            query, _ = parse_query_string(query_str, Item)
        else:
            # matches nothing, so all items proceed normally
            query = FalseQuery()
        items = list(filterfalse(query.match, task.imported_items()))
        log_path = self.config["log_file"].get(Optional(str))
        item_log = (
            ItemLog(Path(log_path).expanduser(), lead=["at import"])
            if log_path and items else None
        )
        try:
            for item in items:
                self.add_item_lyrics(item, False, item_log)
        finally:
            if item_log:
                item_log.close()
    def find_lyrics(self, item: Item) -> Lyrics | None:
        """Return the first lyrics match from the configured source search."""
        return self.find_lyrics_noting(item)[0]
    def find_lyrics_noting(
        self, item: Item
    ) -> tuple[Lyrics | None, list[str]]:
        """``find_lyrics``, plus the item's problems (see ``item_budget``)."""
        album, length = item.album, round(item.length)
        with self.item_budget() as problems, track_title(item.title):
            matches = (
                self.get_lyrics(a, t, album, length)
                for a, t in unique_search_candidates(search_pairs(item))
            )
            return next(filter(None, matches), None), problems
    def _try_write_item(
        self,
        item: Item,
        sylt_data: list[tuple[str, int]] | None = None,
        problems: list[str] | None = None,
    ) -> None:
        """Write tags (including SYLT data, when synced) to the media file,
        logging failures to the error log and to ``problems``.

        A failure sets ``lyrics_write_failed`` on the item, so the next
        ``beet lyrics -w`` retries the write; a success clears it.
        """
        try:
            item.write(tags={"synced_lyrics": sylt_data})
        except Exception as exc:
            self._write_failed(item, exc, problems)
        else:
            self._write_done(item)
    def _write_failed(
        self, item: Item, exc: Exception, problems: list[str] | None
    ) -> None:
        """A tag write failed: log it, and leave the item owing the write."""
        path = displayable_path(item.path)
        self.warn("Failed to write tags for {}: {}", path, exc)
        if problems is not None:
            problems.append(f"tag write: {exc}")
        if getattr(self, "_write_error_fh", None):
            self._write_error_fh.write(f"{path}\t{exc}\n")
            self._write_error_fh.flush()
        if not item.get("lyrics_write_failed", with_album=False):
            item["lyrics_write_failed"] = True
            item.store()
    @staticmethod
    def _write_done(item: Item) -> None:
        """A tag write succeeded: the item owes its file nothing."""
        if "lyrics_write_failed" in item.keys(with_album=False):
            del item["lyrics_write_failed"]
            item.store()
    def _retry_tag_write(self, item: Item, problems: list[str]) -> None:
        """Write the item's stored lyrics to its file again, no fetching."""
        stored = Lyrics.from_item(item)
        self._try_write_item(
            item, sylt_tag(stored), problems
        )
    def _relax_commit_sync(self, lib: Library) -> None:
        """Commit without an fsync, for this command's connection only.

        Every store happens on the main thread's connection, and on the
        music server's HDD RAID0 its commits were half of a bulk run's main
        thread (measured 2026-10-06): in WAL mode each commit fsynced, and
        every 1,000 pages (4 MB) one checkpointed random pages across the
        3 GB file. With ``synchronous=NORMAL`` a commit only appends to the
        WAL, and a 10,000-page checkpoint merges repeated page writes; on a
        copy of that library, 150 run-shaped commits took 2.3s instead of
        22.7s, and one checkpoint ~2s (inside beets' 5s busy timeout).

        Safe in WAL mode: a power cut can lose the last commits, never
        corrupt the file, and lost lyrics are fetched again next run. In
        rollback-journal mode it is not, so that is left alone.
        """
        conn = lib._connection()
        if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            return
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute(f"PRAGMA wal_autocheckpoint = {self.WAL_AUTOCHECKPOINT}")
    def _warm_backends(self) -> None:
        """Initialise backends (and Genius clients) on the main thread.

        Backends hold ``cached_property`` values that lazily build shared
        state (confuse lookups, adapters mounted on the shared session,
        Genius clients). Resolving them here, before any worker threads
        start, avoids a race where several threads initialise them at once
        (duplicate clients, repeated key-file reads, concurrent adapter
        mounts).
        """
        _ = self.per_item_timeout, self.want_synced, self.wait_for_every_source
        with suppress(ImportError):
            # beets' Lyrics detects each text's language with langdetect,
            # when installed, on the worker threads. Its profiles load lazily
            # and not thread-safely: threads starting together got English
            # lyrics tagged "AF", or no language at all (measured).
            from langdetect.detector_factory import init_factory

            init_factory()
        for backend in self.backends:
            backend.warm()
            if isinstance(backend, Genius) and not backend.genius_available:
                self.warn(
                    "Genius is in lyrics.sources but cannot be used ({});"
                    " tracks no other source has lyrics for are logged"
                    " failed and kept out of the skip file",
                    backend._unavailable,
                )

    def _apply_lyrics(
        self,
        item: Item,
        new_lyrics: Lyrics | None,
        write: bool,
        label: object,
        problems: list[str] | None = None,
        writer: Callable[[Item, Any, list[str] | None], None] | None = None,
    ) -> tuple[bool, bool]:
        """Store ``new_lyrics`` (or the configured fallback) on ``item``.

        Applies translation and metadata, stores the item, and optionally
        writes tags to the file; a failed write is added to ``problems``.
        ``label`` is only used for logging. Returns whether the item has
        lyrics afterwards, and whether found lyrics were NOT stored because
        they are unsynced and the item's are synced (``synced: yes``,
        unless ``replace_synced: yes``).

        With ``writer``, the write is handed to it (with the SYLT data and
        ``problems``) instead of done here, and the item is stored owing it
        (``lyrics_write_failed``) until the caller's write succeeds: if the
        run dies first, the next ``-w`` run writes the stored lyrics.

        Nothing found while ``problems`` names a source that could not
        answer leaves the item alone: the fallback would replace lyrics it
        has (``-f``), or, if not empty, keep it out of every later run.
        """
        if new_lyrics:
            self.info("🟢 Found lyrics ({}): {}", new_lyrics.backend, label)
            if translator := self.translator:
                new_lyrics = translator.translate(
                    new_lyrics, Lyrics.from_item(item)
                )
            if (
                self.config["synced"].get(bool)
                and not self.config["replace_synced"].get(bool)
                and has_synced_text(item.lyrics)
                and not new_lyrics.synced
            ):
                self.info(
                    "🔴 Not updating synced lyrics with non-synced ones: {}",
                    label,
                )
                return bool(item.lyrics), True
            for key in LYRICS_META_KEYS:
                item_key = f"lyrics_{key}"
                # ``instrumental`` only exists on beets >= 2.13's Lyrics; on
                # older cores it reads as None and the flag is simply cleared.
                if (value := getattr(new_lyrics, key, None)) is not None:
                    item[item_key] = value
                elif item_key in item.keys(with_album=False):
                    del item[item_key]
            # Keep the canonical LRC text (with timestamps) in both the
            # database and USLT so that Lyrics.from_item() can still detect
            # synced lyrics on the next run and so that players that parse
            # LRC timestamps in USLT continue to work. Pass SYLT data
            # separately so that players with native SYLT support also work.
            lyrics_text = new_lyrics.full_text
            if getattr(new_lyrics, "instrumental", False):
                # beets >= 2.13 empties an instrumental's text and flags it
                # instead. Store the marker: it shows the track was processed,
                # and a non-empty text keeps it out of every later run.
                lyrics_text = INSTRUMENTAL_LYRICS
            sylt_data = sylt_tag(new_lyrics)
        elif problems:
            self.info("🔴 Lyrics not found, not every source answered: {}",
                      label)
            return bool(item.lyrics), False
        else:
            self.info("🔴 Lyrics not found: {}", label)
            lyrics_text = self.config["fallback"].get()
            sylt_data = sylt_tag(None)
        text_changed = changed = lyrics_text not in {None, item.lyrics}
        if not new_lyrics and lyrics_text is not None:
            # The fallback replaces the text, so the source fields that
            # described the old one go (``genius`` on blanked lyrics).
            own = set(item.keys(with_album=False))
            for key in LYRICS_META_KEYS:
                if f"lyrics_{key}" in own:
                    del item[f"lyrics_{key}"]
                    changed = True
        # The same synced text found again still owes an MP3 its SYLT frame
        # if it has none: stock beets stored LRC in USLT and never wrote SYLT
        # (7 of 40 such tracks in the 2026-11-23 sample). Only then is the
        # file's tag read.
        sylt_owed = bool(
            write and sylt_data and not text_changed
            and file_lacks_sylt(item.path)
        )
        # A refetch that returns the same text still owes the file a write
        # if the last one failed. (The source fields are not in the file.)
        owes_write = write and (
            text_changed or sylt_owed or bool(new_lyrics and item.get("lyrics_write_failed", with_album=False))
        )
        if writer and owes_write and not item.get("lyrics_write_failed", with_album=False):
            item["lyrics_write_failed"] = True
            changed = True
        if changed:
            if lyrics_text is not None:
                item.lyrics = lyrics_text
            item.store()
        if owes_write:
            if writer:
                writer(item, sylt_data, problems)
            else:
                self._try_write_item(item, sylt_data, problems)
        return bool(item.lyrics), False

    def add_item_lyrics(
        self, item: Item, write: bool, item_log: ItemLog | None = None
    ) -> None:
        """Fetch and store lyrics for a single item at import. If ``write``,
        then the lyrics will also be written to the file itself. Logs the
        item to ``item_log``, when given.
        """
        def log(status: str, lyrics=None, detail=()) -> None:
            if item_log:
                item_log.write(item, status, lyrics, detail)

        if self.config["local"]:
            return
        if not self.config["force"] and item.lyrics:
            self.info("🔵 Lyrics already present: {}", item)
            log("present")
            return
        if self.config["keep_synced"].get(bool) and has_synced_text(
            item.lyrics
        ):
            self.info("🔵 Keeping synced lyrics: {}", item)
            log("kept_synced")
            return
        found = None
        try:
            found, problems = self.find_lyrics_noting(item)
            problems = [] if found else problems
            _, kept = self._apply_lyrics(item, found, write, item, problems)
        except Exception as exc:
            log("failed", found, [f"error: {exc}"])
            raise
        status, detail = result_status(found, problems, kept)
        log(status, found, detail)
    def _backend_on_cooldown(self, name: str) -> bool:
        """Return whether the backend is currently paused by the breaker."""
        with self._health_lock:
            return (
                self._backend_cooldown_until.get(name, 0.0) > time.monotonic()
            )
    def _record_backend_result(self, name: str, failed: bool) -> None:
        """Track consecutive per-backend errors and trip the breaker.
        After ``BACKEND_ERROR_THRESHOLD`` consecutive errors the backend is
        skipped for ``BACKEND_COOLDOWN_SECONDS`` so a dead source (site down,
        exhausted API quota) does not cost retries and timeouts on every
        remaining item. Any success or clean no-result resets the count.
        """
        with self._health_lock:
            if not failed:
                self._backend_errors[name] = 0
                return
            errors = self._backend_errors.get(name, 0) + 1
            if errors >= self.BACKEND_ERROR_THRESHOLD:
                self._backend_cooldown_until[name] = (
                    time.monotonic() + self.BACKEND_COOLDOWN_SECONDS
                )
                self._backend_errors[name] = 0
                self.warn(
                    "Pausing {} backend for {:.0f}s after {} consecutive"
                    " errors",
                    name,
                    self.BACKEND_COOLDOWN_SECONDS,
                    errors,
                )
            else:
                self._backend_errors[name] = errors
    def _wait_for_a_source(self, stop: threading.Event) -> None:
        """``beet lyrics``: while every source is cooling down, wait.

        Failing the item instead fails the library: with the LRCLIB mirror
        the only source, 16 threads failed ~150k items "cooling down" per
        300s pause (measured 2026-10-07). Imports do not wait: Soularr
        kills one at 900s. Returns early once ``stop`` is set (interrupt).

        A source that paused itself (``Backend.paused_for``: Genius blocked
        by Cloudflare) counts as cooling down too: with Genius the only
        source, a 10-minute pause otherwise failed every item the threads
        reached in it.

        With ``wait_for_every_source``, it waits while ANY source is cooling
        down or paused, until every one can be asked: a run over several
        sources (the backfill's lrcmux + Genius) otherwise asks only the
        others during a Genius pause, and fails every track they miss.
        """
        # min: some source can be asked; max: every source can be.
        pick = max if self.wait_for_every_source else min
        while not stop.is_set():
            # Outside _health_lock: paused_for takes the backend's own lock.
            paused = [b.paused_for() for b in self.backends]
            with self._health_lock:
                now = time.monotonic()
                resume = pick(
                    (
                        max(
                            self._backend_cooldown_until.get(
                                b.__class__.name, 0.0
                            ),
                            now + pause,
                        )
                        for b, pause in zip(self.backends, paused)
                    ),
                    default=0.0,
                )
                if resume <= now:
                    return
                # Within a second, not equal: a pause's resume is
                # now + paused_for(), whose clock read differs per call.
                announce = abs(resume - self._announced_resume) > 1.0
                self._announced_resume = resume
            if announce:
                self.info(
                    "{} cooling down; waiting {} before asking again",
                    "A source is" if self.wait_for_every_source
                    else "Every source is",
                    human_duration(resume - now),
                )
            stop.wait(resume - now)

    @cached_property
    def wait_for_every_source(self) -> bool:
        """``wait_for_every_source``, resolved once (read on worker
        threads)."""
        return self.config["wait_for_every_source"].get(bool)

    @contextmanager
    def item_budget(self) -> Iterator[None]:
        """Bound the time one ITEM may spend fetching lyrics.

        An item can cost many requests: every search candidate is tried
        against every source. A source that accepts connections and then says
        nothing burns ~44s per request, and one that trickles bytes resets
        the read timeout indefinitely. Lyrics run inside a beets import
        Soularr kills at 900s, so the item gives up instead, leaving the rest
        of the album its time. The deadline is checked between sources and
        also enforced inside each request (:class:`DeadlineAdapter`) and
        Genius's retry loop. The backend cooldown then keeps later items away
        from a source that keeps failing.

        Per thread, so the threaded path bounds each worker's current item.
        Yields the item's problem list: every source that errored, ran out of
        time or was skipped on cooldown, so "no source has lyrics" can be told
        apart from "a source could not be asked" (logged as ``failed``).
        """
        budget = self.per_item_timeout
        previous = (
            getattr(self._item, "deadline", None),
            getattr(self._item, "problems", None),
        )
        self._item.deadline = (
            time.monotonic() + budget if budget > 0 else None
        )
        problems: list[str] = []
        self._item.problems = problems
        try:
            yield problems
        finally:
            self._item.deadline, self._item.problems = previous
    def _note_problem(self, problem: str) -> None:
        """Record why a source gave no answer for the current item."""
        problems = getattr(self._item, "problems", None)
        if problems is not None and problem not in problems:
            problems.append(problem)

    def _budget_spent(self) -> bool:
        """Whether this item's lyrics budget is used up."""
        deadline = getattr(self._item, "deadline", None)
        return deadline is not None and time.monotonic() >= deadline

    def get_lyrics(self, artist: str, title: str, *args) -> Lyrics | None:
        """Get first found lyrics, trying each source in turn.
        A failure in one backend (network or unexpected response data) must
        never abort the whole run, so any exception is logged, recorded
        against the backend's health, and the next backend is tried.

        The per-source lines are debug: at bulk-run scale they were several
        console lines per search candidate. The outcome is logged once per
        item, and in full in the item log (``--log-file``).
        """
        self.debug("Fetching lyrics for {} - {}", artist, title)
        instrumental_version = is_instrumental_version(title)
        for backend in self.backends:
            name = backend.__class__.name
            if self._budget_spent():
                self.debug(
                    "  ✗ Out of time for this track ({:.0f}s), skipping the"
                    " remaining source(s)", self.per_item_timeout,
                )
                self._note_problem(
                    f"out of time ({self.per_item_timeout:g}s)"
                    f" before {name}"
                )
                return None
            if self._backend_on_cooldown(name):
                self.debug("  – Skipping {} (cooling down)", name)
                self._note_problem(f"{name}: cooling down")
                continue
            try:
                lyrics_info = backend.fetch(artist, title, *args)
            except ItemBudgetSpent:
                # Not the source's fault: the sources before it may have
                # spent the time. Its health is left as it was.
                self.info(
                    "  ✗ Out of time for this track ({:.0f}s) in {}",
                    self.per_item_timeout, name,
                )
                self._note_problem(
                    f"{name}: out of time ({self.per_item_timeout:g}s)"
                )
                return None
            except SourceUnavailable as exc:
                # Pausing itself, or no usable key: not a failure of the
                # source, but this track went unasked.
                self.debug("  – {} unavailable: {}", name, exc)
                self._note_problem(f"{name}: {exc}")
                continue
            except Exception as exc:
                self._record_backend_result(name, failed=True)
                self.warn("  ✗ {} failed: {}", name, exc)
                self._note_problem(f"{name}: {exc}")
                continue
            self._record_backend_result(name, failed=False)
            if (
                lyrics_info
                and instrumental_version
                and not getattr(lyrics_info, "instrumental", False)
            ):
                # Every source already refuses these; lyrics on an
                # instrumental version are vocal lyrics on the wrong track.
                self.debug(
                    "  ✗ {} has lyrics for an instrumental version", name
                )
                lyrics_info = None
            if lyrics_info and not getattr(lyrics_info, "instrumental", False):
                text = clean_text(
                    lyrics_info.text, self.want_synced, title, artist
                )
                if not text:
                    self.debug("  ✗ {} has no words, only file info", name)
                    lyrics_info = None
                elif text != lyrics_info.text:
                    lyrics_info = replace(lyrics_info, text=text)
            if lyrics_info:
                self.debug("  ✓ Found via {}", name)
                return lyrics_info
            self.debug("  ✗ No result from {}", name)
        return None
