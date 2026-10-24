"""fastart: fetch album art without holding up the import, and only art that fits.

Measured by beettiming on the music server (beets 2.14.1, run 862e3c48,
2026-10-09, 3,535 albums at 1,692 an hour): fetchart's import stage was busy 98%
of the wall time, the bottleneck. It fetches one album at a time, and 2.03h of
its 2.05h was waiting on HTTP. The other stages had room: the file work was at
60%, the lookup at 38%. And some of the covers it picked were for another album.
This plugin changes how fetchart behaves, not its code. Four parts, each one
switched by its own setting:

1. Overlapped fetch (`workers`). fetchart's stage hands the album to a pool of
   `workers` threads and returns at once. The album waits for its art only in
   fetchart's own `import_task_files` listener, which runs after the files have
   moved, so up to `workers` albums are fetched while the pipeline does
   everything else. Albums still go through every stage in order (it isn't a
   multi-coroutine stage, which would reorder them), and beets' 16-slot queues
   bound how far the fetches run ahead. The worker gets a copy of the album,
   since beets reloads the task's own copy as soon as the stage returns. A fetch
   that raises costs that album its art and is logged; the import goes on
   (fetchart's own stage would have aborted it). `beet fetchart` stays
   synchronous: only an import is overlapped.

2. Art already in the files (`embedded`). Before anything is fetched, the first
   track's embedded front cover (or its first image) is taken when it passes
   fetchart's own minwidth/ratio checks. Soularr's downloads often carry one, and
   beets' scrub keeps it, so those albums need no network at all, and the cover
   file matches what is embedded (embedart with `ifempty` keeps the embedded copy;
   without this, the remote fetch could put a different cover beside it). Read on
   the stage thread, before the files move. One narrower than `prefer_width` is
   only held, as in 6.: the sources are asked for a bigger one, and the embedded
   one is used only if none has it. A bigger one found this way is embedded over
   the small one too, whatever embedart's `ifempty` says (needs embedart's
   `remove_art_file` off, the default).

3. Only covers that fit (`validate`).
   - iTunes: fetchart takes a search result only when artist and album are
     byte-for-byte equal to beets' fields, and otherwise takes the FIRST result
     whatever it is. Nothing downstream checks: `cautious` only affects the
     filesystem source. So an "&", a "(Deluxe Edition)" or a " - EP" missed the
     exact test and the album got whatever iTunes ranked first, often another
     album. Here a result counts only when artist and album match after
     normalising (case, width, punctuation, "&"/"and", a leading "the", trailing
     edition and EP/single qualifiers) or are within `max_distance` by beets' own
     string distance, and its track count is close to the album's. The best of
     those come first; with none, the next source is asked.
   - Last.fm: `album.getinfo?mbid=` answers with whatever album Last.fm has
     mapped to that MBID; its name and artist are now checked the same way.
   Each album records how its art was found in the flexible field `art_match`:
   embedded, release (Cover Art Archive by release MBID), matched-source (the
   `cover_art_url` the matched source gave, Deezer's own cover), release-group,
   itunes-validated, lastfm-validated, spotify-id, or the source's name.

4. iTunes over lanes (`itunes_proxy`). Apple answers 429 at roughly 35-40
   searches a minute from one IP (20 in that run). With `itunes_proxy` set, the
   searches go out over `itunes_lanes` lanes, one per exit of the sticky proxy
   rotator, plus this host's own IP (`itunes_direct_lane`), each paced to
   `itunes_per_minute`. This reuses discogspacer's lanes and pacer, but a 429
   benches only the lane that got it: unlike Discogs' second limiter, Apple's is
   per IP. The search is then sent again on another lane. A lane that can't
   connect sits out a minute, and the search is resent. Image downloads come from
   Apple's CDN and go direct.

Every other fetchart request (Cover Art Archive, Last.fm, the image downloads)
also keeps its connection alive: fetchart opens a new session, and so a new
TLS handshake, per request. Cover Art Archive is asked for the front cover
directly (`caa_direct`) instead of its image listing first, which halves its
requests; a connection error or 5xx is tried twice more
(Cover Art Archive has both now and then), and a host that fails
`host_failures` requests in a row is skipped for `host_cooldown` seconds, so
its outage doesn't hold every album up. And a cover resized to `maxwidth` no longer leaves
its original download behind in beets' temp dir.

5. Every source that still answers (`sources`, fetchart's syntax). Exact IDs
   first, checked guesses after, the release group last. Besides fetchart's own
   (Amazon moved to the host that still serves; Wikipedia matched by whole name
   and both artist spellings), four of fastart's:
   - upc: the album's barcode on Deezer, then in the iTunes store of its
     release country and the US: an exact ID, no name search;
   - discogs: the linked Discogs release's primary image (via discogs_client,
     so through discogspacer's lanes and pacing);
   - deezer: Deezer's album search, checked like iTunes';
   - mbsearch: an album without a MusicBrainz release group (Deezer or Discogs
     matched it) is looked up on the mirror, then its group's cover on Cover Art
     Archive.
   iTunes is searched store by store (`itunes_countries`, at most
   `itunes_max_storefronts`), starting with the release country's store and the
   stores for the scripts the names are written in: on 14 albums from the
   10-09 import the US store had 3, the album's own store 9.

6. Bigger covers (`prefer_width`). A fitting cover narrower than this is held
   while the remaining sources are asked for a bigger one; it is used only if
   none has one. 2026-10-10 drive: 50 of 54 albums at 1000px or more, 32
   without it. An embedded cover is held the same way (2.).

7. Batches (`beet fetchart`, importguard's `importcheck --repair` art pass and
   backfill) fetch `workers` albums at a time too; art is placed in order. An
   album no source had art for is stamped `art_tried` (unix time).

8. The cover goes in with the tags (`embed_at_write`). embedart embeds on
   `art_set`, after the files stage has already written each file's tags: a
   second write per file, and a whole-file rewrite, as the cover outgrows the
   tag padding. Measured on the music server (run 939a8918, 2026-10-10): 16.9 of
   the files stage's 55.6 minutes went to those second writes, with the files
   stage the import's bottleneck. Since the fetch runs ahead (1.), the cover is
   usually known by the time the files stage writes an album's tags, so it is
   added to that write: beets' `write` event lets a listener extend the tags.
   Exactly what embedart would have embedded (its maxwidth, its `ifempty`: a
   track that already has art keeps it, unless the cover replaces a small
   embedded one, 2.), and embedart's own pass then skips an album whose every
   track has it. A fetch not finished at that point, a track whose write
   failed, or an embedart setting this doesn't mirror (`compare_threshold`,
   `clearart_on_import`) leaves it to embedart, as before.

9. Discogs images of any shape (`discogs_min_edge`). Discogs often has the only
   image of an obscure release, but as a photo or scan of the sleeve: of 368
   albums no source had art for (2026-10-24 backfill), 68 had a Discogs image by
   release ID that fetchart turned away as not square (5-52% off) and 15 as
   under 300px. A Discogs image, by release ID or from `discogssearch` (a
   release search checked by name, then by the release's own track count; for
   albums without a release ID; up to four Discogs requests, so it goes last),
   is made square before fetchart's checks: padded to square on its own border
   colour, after upscaling it (Lanczos) when even its long side is under
   fetchart's `minwidth`. A short side under `discogs_min_edge` is refused. A
   shaped image is only held, whatever `prefer_width`: a real cover from any
   later source wins over it. The album
   gets `art_padded` / `art_upscaled`; `art_match` is discogs-id or
   discogs-search. Every other source keeps `enforce_ratio`: there an odd shape
   is a back cover or a gatefold.

With beettiming loaded, each album gets an `art` span `fetch` (on the pool
thread: which source won, how) and `wait` (how long the file stage waited for the
art). If `wait` stays near zero, art no longer holds up the import.

Config (all optional):

    fastart:
        workers: 8              # 0 = fetch inline, as fetchart does
        embedded: yes
        validate: yes
        max_distance: 0.15      # beets string distance still counted a match
        itunes_proxy: ""        # e.g. http://100.64.10.14:3128; empty = no lanes
        itunes_lanes: 13
        itunes_direct_lane: yes
        itunes_per_minute: 20
        caa_direct: yes         # Cover Art Archive's front cover in one request
        sources: []             # empty: fetchart's own; see 5.
        itunes_countries: [us, gb, de, fr, jp, br, it, es, nl, se]
        itunes_max_storefronts: 6
        prefer_width: 1000      # 0: the first fitting cover wins
        host_failures: 3        # failed requests in a row before a host is skipped
        host_cooldown: 300      # seconds it is skipped for
        embed_at_write: yes     # see 8.
        discogs_min_edge: 150   # see 9.

Needs discogspacer.py in the same pluginpath when `itunes_proxy` is set (it
need not be in `plugins:`).
"""
import contextvars
import functools
import importlib
import os
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from beets import logging
from beets.plugins import BeetsPlugin

_log = logging.getLogger("beets")

_stats_lock = threading.Lock()
_stats = {"albums": 0, "embedded": 0, "embedded_replaced": 0, "failed": 0,
          "no_art": 0,
          "itunes_searches": 0, "itunes_rejected": 0, "itunes_429": 0,
          "lastfm_rejected": 0, "host_skips": 0, "itunes_more_stores": 0,
          "itunes_found_elsewhere": 0, "albums_embedded_at_write": 0,
          "tracks_embedded_at_write": 0}


def _count(key, n=1):
    with _stats_lock:
        _stats[key] += n


# ----------------------------------------------------------------- matching


# A trailing "(Deluxe Edition)", "[2011 Remaster]", "(Bonus Track Version)" ...
_EDITION = re.compile(
    r"\s*[(\[][^)\]]*\b(deluxe|edition|remaster(ed)?|expanded|anniversary|bonus|"
    r"version|special|explicit|clean|reissue|mono|stereo)\b[^)\]]*[)\]]\s*$",
    re.IGNORECASE)
# iTunes' "Title - EP" / "Title - Single", and beets' "Title EP".
_RELEASE_TYPE = re.compile(r"(?<=\S)\s*(-\s*)?\b(ep|single)\s*$", re.IGNORECASE)


def normalise(text):
    """`text` reduced to what two catalogues spelling one title still share."""
    s = unicodedata.normalize("NFKC", text or "").casefold()
    previous = None
    while previous != s:
        previous = s
        s = _EDITION.sub("", s)
        s = _RELEASE_TYPE.sub("", s)
    s = s.replace("&", " and ")
    s = re.sub(r"[^\w\s]|_", " ", s)
    s = " ".join(s.split())
    if s.startswith("the "):
        s = s[4:]
    return s


def _string_dist(a, b):
    from beets.autotag.distance import string_dist
    return string_dist(a, b)


def name_distance(want, got):
    """0.0 when `got` names the same thing as `want` once normalised, else beets'
    string distance between the normalised forms (1.0 when either is empty)."""
    a, b = normalise(want), normalise(got)
    if not a or not b:
        return 0.0 if (want or "").strip() == (got or "").strip() and want else 1.0
    if a == b:
        return 0.0
    return _string_dist(a, b)


def tracks_fit(want, got):
    """Whether a release of `got` tracks can be one of `want`, when both are known."""
    if not want or not got:
        return True
    return abs(int(got) - int(want)) <= max(2, round(int(want) * 0.25))


def rank_matches(results, albumartist, album, n_items, max_distance,
                 artist_of, title_of, tracks_of, url_of):
    """The `results` (any catalogue's albums, read through the four accessors)
    that are this album, as (url, result), best first."""
    fits = []
    for i, result in enumerate(results):
        try:
            got_artist, got_title, url = artist_of(result), title_of(result), url_of(result)
            tracks = tracks_of(result)
        except (KeyError, TypeError, IndexError, AttributeError):
            continue
        if not url:
            continue
        artist_d = name_distance(albumartist, got_artist)
        album_d = name_distance(album, got_title)
        if artist_d > max_distance or album_d > max_distance:
            continue
        # A bigger edition of the same title ("Definitely Maybe (Deluxe Edition
        # Remastered)", 44 tracks) shares the cover; a shorter one (an EP or a
        # single of the title track) usually doesn't.
        superset = album_d == 0.0 and tracks and n_items and int(tracks) >= int(n_items)
        if not (superset or tracks_fit(n_items, tracks)):
            continue
        # Equal once normalised, the one spelt as beets spells it goes first:
        # "Title" before "Title - EP".
        spelt = (str(got_title).casefold() == (album or "").casefold()
                 and str(got_artist).casefold() == (albumartist or "").casefold())
        fits.append((artist_d + album_d, not spelt, i, url, result))
    return [(fit[3], fit[4]) for fit in sorted(fits, key=lambda f: f[:3])]


def rank_itunes(results, albumartist, album, n_items, max_distance):
    """iTunes search results that are this album, best first (artwork URLs)."""
    return [url for url, _ in rank_matches(
        results, albumartist, album, n_items, max_distance,
        lambda r: r["artistName"], lambda r: r["collectionName"],
        lambda r: r.get("trackCount"), lambda r: r["artworkUrl100"])]


def rank_deezer(results, albumartist, album, n_items, max_distance):
    """Deezer albums that are this album, best first (cover URLs, biggest)."""
    return [url for url, _ in rank_matches(
        results, albumartist, album, n_items, max_distance,
        lambda r: r["artist"]["name"], lambda r: r["title"],
        lambda r: r.get("nb_tracks"),
        lambda r: r.get("cover_xl") or r.get("cover_big"))]


# iTunes storefronts to try, by the scripts an album's names are written in. A
# Japanese, Cyrillic or Korean album is usually only in its own country's store.
_SCRIPT_STOREFRONTS = (
    (re.compile(r"[぀-ヿㇰ-ㇿ]"), ("jp",)),
    (re.compile(r"[가-힯ᄀ-ᇿ]"), ("kr",)),
    (re.compile(r"[Ѐ-ӿ]"), ("ru", "ua", "kz")),
    (re.compile(r"[Ͱ-Ͽ]"), ("gr",)),
    (re.compile(r"[֐-׿]"), ("il",)),
    (re.compile(r"[؀-ۿ]"), ("ae", "eg")),
    (re.compile(r"[฀-๿]"), ("th",)),
    (re.compile(r"[一-鿿]"), ("tw", "hk", "cn", "jp")),
)
# MusicBrainz release countries that are no storefront (Europe, worldwide ...).
_NOT_STOREFRONTS = frozenset(("xe", "xw", "xu", "xg", "xc", "xk", "xm"))


def storefronts(album, configured, cap):
    """iTunes storefronts to search for `album`, most likely first: its release
    country (from MusicBrainz), the stores for the scripts its names use, then
    `configured`; at most `cap`."""
    order = []
    country = str(getattr(album, "country", "") or "").strip().lower()
    if re.fullmatch(r"[a-z]{2}", country) and country not in _NOT_STOREFRONTS:
        order.append(country)
    text = f"{album.albumartist or ''} {album.album or ''}"
    for pattern, codes in _SCRIPT_STOREFRONTS:
        if pattern.search(text):
            order.extend(codes)
    order.extend(c.strip().lower() for c in configured)
    seen = []
    for code in order:
        if code and code not in seen:
            seen.append(code)
    return seen[:max(1, cap)]


# ------------------------------------------------------------------- timing


def _timing_span(name, **extra):
    """beettiming's span when it's loaded (kind "art"), else nothing."""
    module = sys.modules.get("beetsplug.beettiming")
    span = getattr(module, "_span", None)
    if span is None:
        return _no_span()
    return span("art", name, plugin="fastart", **extra)


@contextmanager
def _no_span():
    yield None


def _note(frame, **fields):
    if frame is not None:
        frame["extra"].update(fields)


# --------------------------------------------------------- keep-alive requests


_sessions = threading.local()


def _thread_session():
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry

    session = getattr(_sessions, "session", None)
    if session is None:
        session = requests.Session()
        session.headers = {"User-Agent": "beets"}
        # Cover Art Archive answers 500 or drops the connection now and then
        # (2026-10-10 drive: 2 of ~80 calls); one blip cost an album its exact
        # cover. Connection errors and 5xx are retried; a read timeout (10s
        # already) is not. A Retry-After is not slept on: urllib3 would sleep
        # whatever a 503/429 asks, uncapped, with the album's files waiting.
        retry = Retry(total=2, connect=2, read=0, status=2, backoff_factor=0.5,
                      status_forcelist=(500, 502, 503, 504),
                      allowed_methods=frozenset({"GET"}), raise_on_status=False,
                      respect_retry_after_header=False)
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _sessions.session = session
    return session


class HostBreaker:
    """Stops asking a host that keeps failing, for a while.

    On the 2026-10-10 drive Cover Art Archive dropped or 5xx'd 26 of 60 calls
    for a stretch; with it first, each album then sat through its failures and
    retries (fetch p50 10s) and the file stage waited on art for 41% of the run.
    After `failures` requests in a row fail (a connection error, a timeout, or a
    5xx once retries are spent) the host is skipped for `cooldown` seconds, so
    albums go straight to the next source. Then one request is let through: an
    answer reopens the host, another failure skips it again. A 404 is an answer."""

    def __init__(self, failures=3, cooldown=300.0, clock=time.monotonic):
        self.failures = failures
        self.cooldown = cooldown
        self._clock = clock
        self._lock = threading.Lock()
        self._hosts = {}  # host -> {"fails", "until", "trial"}

    def allow(self, host):
        with self._lock:
            state = self._hosts.get(host)
            if state is None or not state["until"]:
                return True
            if self._clock() < state["until"] or state["trial"]:
                return False
            state["trial"] = True  # one request finds out whether it's back
            return True

    def record(self, host, ok):
        with self._lock:
            state = self._hosts.setdefault(host, {"fails": 0, "until": 0.0, "trial": False})
            if ok:
                if state["until"]:
                    _log.info("fastart: {} is answering again", host)
                state.update(fails=0, until=0.0, trial=False)
                return
            state["fails"] += 1
            state["trial"] = False
            if state["fails"] >= self.failures:
                if not state["until"]:
                    _log.warning("fastart: {} failed {} requests in a row; skipping it "
                                 "for {:.0f}s", host, state["fails"], self.cooldown)
                state["until"] = self._clock() + self.cooldown


_breaker = HostBreaker()


def logged_get(log, *args, **kwargs):
    """fetchart's `_logged_get` (same arguments, headers, default timeout and
    environment proxies) over this thread's kept-alive session, not asking a
    host that keeps failing (HostBreaker)."""
    from urllib.parse import urlsplit

    import requests

    send_kwargs = {k: kwargs.pop(k) for k in ("stream", "verify", "proxies", "cert",
                                              "timeout") if k in kwargs}
    send_kwargs.setdefault("timeout", 10)
    message = kwargs.pop("message", "getting URL")
    session = _thread_session()
    prepped = session.prepare_request(requests.Request("GET", *args, **kwargs))
    settings = session.merge_environment_settings(prepped.url, {}, None, None, None)
    log.debug("{}: {.url}", message, prepped)
    host = urlsplit(prepped.url).hostname or ""
    if not _breaker.allow(host):
        _count("host_skips")
        # What fetchart's sources already treat as "no answer".
        raise requests.ConnectionError(f"fastart: {host} is failing, skipped for now")
    try:
        response = session.send(prepped, **{**send_kwargs, **settings})
    except requests.RequestException:
        _breaker.record(host, False)
        raise
    _breaker.record(host, response.status_code < 500)
    return response


# ------------------------------------------------------------------ iTunes lanes


def _lanes_module():
    return importlib.import_module("beetsplug.discogspacer")


def build_itunes_lanes(proxy, lanes, direct, per_minute, dp=None, clock=None, sleep=None):
    """A lane pool for iTunes searches: discogspacer's lanes and pacer, but a 429
    benches only the lane that got it (Apple limits per IP)."""
    dp = dp or _lanes_module()

    class ItunesLanePool(dp.LanePool):
        def give_back(self, lane, slot, response=None):
            # No Discogs headers to read, and no park-everything on a 429.
            lane.pacer.settle(slot)
            with self._cond:
                lane.busy = False
                self._cond.notify()

    kwargs = {} if clock is None else {"clock": clock}
    built = []
    if direct:
        built.append(dp.Lane("direct", dp._lane_session(None),
                             dp.Pacer(headroom=0, limit=per_minute, **kwargs)))
    for n in range(lanes if proxy else 0):
        built.append(dp.Lane(f"proxy-{n + 1}", dp._lane_session(proxy),
                             dp.Pacer(headroom=0, limit=per_minute, **kwargs)))
    if not built:
        raise ValueError("no iTunes lanes: set itunes_lanes above 0 or keep itunes_direct_lane")
    pool_kwargs = dict(kwargs)
    if sleep is not None:
        pool_kwargs["sleep"] = sleep
    return ItunesLanePool(built, **pool_kwargs)


def lane_request(pool, dp=None):
    """A `request(url, **kwargs)` for ITunesStore that sends over `pool`."""
    dp = dp or _lanes_module()

    def request(url, **kwargs):
        kwargs.pop("message", None)
        kwargs.setdefault("timeout", 10)
        kwargs["headers"] = {"User-Agent": "beets", **(kwargs.get("headers") or {})}
        tried = []
        while True:
            lane, slot = pool.borrow(avoid=tried)
            response = None
            try:
                attempt = dict(kwargs)
                # Per attempt: requests ranks HTTP(S)_PROXY from the environment
                # above session.proxies but below these (see discogspacer).
                if lane.session.proxies:
                    attempt["proxies"] = dict(lane.session.proxies)
                response = lane.session.get(url, **attempt)
            except Exception as exc:
                if not dp._never_sent(exc) or len(tried) + 1 >= len(pool.lanes):
                    raise
                pool.bench(lane, dp.BENCH)
                tried.append(lane)
                _log.warning("fastart: iTunes lane {} could not connect ({}); benched "
                             "for {:.0f}s, retrying on another lane",
                             lane.name, type(exc).__name__, dp.BENCH)
                continue
            finally:
                pool.give_back(lane, slot, response)
            if response.status_code == 429:
                _count("itunes_429")
                pool.bench(lane, dp._retry_after(response.headers))
                tried.append(lane)
                if len(tried) < len(pool.lanes):
                    continue
            return response

    return request


# --------------------------------------------------------------- the sources


def validated_itunes_get(source, max_distance, request=None, countries=("us",),
                         max_storefronts=1):
    """ITunesStore.get, yielding only results that are this album, searched for
    store by store (storefronts()) until one has it.

    Measured 2026-10-10 on 14 albums from the 10-09 import (Japanese, Russian,
    Finnish, Brazilian, Italian, French...): the US store had 3, the album's own
    country's store 9. A search by artist alone found nothing more."""
    import requests

    from beetsplug.fetchart import MetadataMatch

    send = request or source.request

    def get(album, plugin, paths):
        if not (album.albumartist and album.album):
            return
        suffix = ("100000x100000-999" if source._config["high_resolution"].get(bool)
                  else "1200x1200bb")
        n_items = getattr(album, "_fastart_n_items", None)
        stores = storefronts(album, countries, max_storefronts)
        any_results = False
        for n, country in enumerate(stores):
            payload = {"term": f"{album.albumartist} {album.album}", "entity": "album",
                       "media": "music", "limit": 200, "country": country}
            _count("itunes_searches")
            if n:
                _count("itunes_more_stores")
            try:
                response = send(source.API_URL, params=payload)
                if response.status_code == 429:
                    return  # every lane is out of budget: try other sources
                response.raise_for_status()
                results = response.json()["results"]
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                source._log.debug("iTunes search ({}) failed: {}", country, exc)
                continue
            any_results = any_results or bool(results)
            urls = rank_itunes(results, album.albumartist, album.album, n_items,
                               max_distance)
            if urls:
                if n:
                    _count("itunes_found_elsewhere")
                for url in urls:
                    yield source._candidate(url=url.replace("100x100bb", suffix),
                                            match=MetadataMatch.EXACT)
                return
        if any_results:
            _count("itunes_rejected")
            source._log.debug("iTunes: nothing in {} is {} - {}", ",".join(stores),
                              album.albumartist, album.album)

    return get


CAA = "https://coverartarchive.org"


def direct_caa_get(source):
    """CoverArtArchive.get asking for the front cover by URL, one request.

    fetchart first downloads the release's image listing, then the image; both
    live on archive.org, which answered in 4-7s a file on the 2026-10-10 drive,
    so the listing doubled every album's wait. `/release/<mbid>/front-<size>`
    redirects straight to the front cover (or answers 404 at once when there is
    none). Same thumbnail choice as fetchart: the `maxwidth`-sized one when CAA
    makes that size (250, 500, 1200), else the original."""
    from beetsplug.fetchart import MetadataMatch

    def get(album, plugin, paths):
        size = plugin.maxwidth if plugin.maxwidth in source.VALID_THUMBNAIL_SIZES else None
        front = f"front-{size}" if size else "front"
        if "release" in source.match_by and album.mb_albumid:
            yield source._candidate(url=f"{CAA}/release/{album.mb_albumid}/{front}",
                                    match=MetadataMatch.EXACT)
        if "releasegroup" in source.match_by and album.mb_releasegroupid:
            yield source._candidate(
                url=f"{CAA}/release-group/{album.mb_releasegroupid}/{front}",
                match=MetadataMatch.FALLBACK)

    return get


def validated_lastfm_get(source, max_distance):
    """LastFM.get, taking the images only when Last.fm's album is this one: by
    MBID first, then (no MBID, or Last.fm has nothing under it) by name."""
    import requests

    def lookup(album, params):
        try:
            response = source.request(source.API_URL, params={
                "method": "album.getinfo", "api_key": source.key, "format": "json",
                **params})
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            source._log.debug("lastfm: error receiving response: {}", exc)
            return None
        if "error" in data:
            source._log.debug("lastfm: no album for {}: {}", params, data.get("message"))
            return None
        try:
            info = data["album"]
            name, artist = info["name"], info["artist"]
            images = {image["size"]: image["#text"] for image in info["image"]}
        except (KeyError, TypeError):
            return None
        if (name_distance(album.album, name) > max_distance
                or name_distance(album.albumartist, artist) > max_distance):
            _count("lastfm_rejected")
            source._log.debug("lastfm: {} is {} - {}, not {} - {}", params,
                              artist, name, album.albumartist, album.album)
            return None
        return images

    def get(album, plugin, paths):
        images = None
        if album.mb_albumid:
            images = lookup(album, {"mbid": album.mb_albumid})
        if not images and album.albumartist and album.album:
            images = lookup(album, {"artist": album.albumartist, "album": album.album,
                                    "autocorrect": 1})
        for size in source.SIZES:
            if images and images.get(size):
                yield source._candidate(url=images[size], size=source.SIZES[size])

    return get


def wikipedia_get(source):
    """Wikipedia.get with the album matched by its whole name, not as a pattern.

    fetchart's DBpedia query keeps any album whose name CONTAINS the title, as a
    regex: "The Wall" also takes "Is There Anybody Out There? The Wall Live", and
    a "?" or "(" in a title breaks the query. It also title-cases the artist
    ("The xx" -> "The Xx"), which finds nothing; both spellings are tried."""
    inner = source.get
    source.SPARQL_QUERY = source.SPARQL_QUERY.replace(
        'FILTER ( regex(?name, "{album}", "i") )',
        'FILTER ( lcase(str(?name)) = lcase("{album}") )')

    class Exact(str):
        def title(self):
            return str(self)

    def literal(text):
        return (text or "").replace("\\", "\\\\").replace('"', '\\"')

    def get(album, plugin, paths):
        if not (album.albumartist and album.album):
            return
        tried = []
        for artist in (Exact(literal(album.albumartist)), literal(album.albumartist)):
            spelt = artist.title()
            if spelt in tried:
                continue
            tried.append(spelt)
            proxy = _AlbumView(album, albumartist=artist, album=literal(album.album))
            found = False
            for candidate in inner(proxy, plugin, paths):
                found = True
                yield candidate
            if found:
                return

    return get


class _AlbumView:
    """`album` with some fields replaced, for a source that only reads it."""

    def __init__(self, base, /, **fields):
        self._album = base
        self._fields = fields

    def __getattr__(self, name):
        if name in self._fields:
            return self._fields[name]
        return getattr(self._album, name)


def fix_amazon(source):
    """Amazon: images.amazon.com answers 403 now (2026-10-10); the same path on
    m.media-amazon.com still serves the cover. Image 02 is the same picture as 01,
    and an unknown ASIN gets a 1x1 GIF, which `minwidth` must turn away."""
    source.URL = "https://m.media-amazon.com/images/P/{}.{:02d}.LZZZZZZZ.jpg"
    source.INDICES = (1,)


DEEZER_API = "https://api.deezer.com"
DEEZER_HEADERS = {"Accept-Language": "en"}
ITUNES_LOOKUP = "https://itunes.apple.com/lookup"


def _deezer_get(log, url, params=None):
    """A Deezer API call: through fastsources' paced, quota-aware session when it
    is installed (shared with the lookups' budget), else a kept-alive request.

    Always in English: Deezer names its Various Artists entity in the caller's
    language ("Verschiedene Interpreten" from a German IP), and rank_deezer
    compares that name with beets' "Various Artists"."""
    module = sys.modules.get("beetsplug.deezer")
    shim = getattr(module, "requests", None)
    if shim is not None and hasattr(shim, "limit"):  # fastsources' DeezerRequests
        return shim.get(url, params=params, headers=DEEZER_HEADERS, timeout=10)
    return logged_get(log, url, params=params, headers=DEEZER_HEADERS)


def _barcode(album):
    """The album's barcode (beets keeps it on the items), digits only."""
    value = ""
    try:
        value = album.get("barcode") or ""
        if not value:
            item = album.items().get()
            value = getattr(item, "barcode", "") or ""
    except Exception:
        pass
    digits = re.sub(r"\D", "", str(value))
    return digits if len(digits) >= 8 else ""


def _flex_int(album, *names):
    for name in names:
        try:
            value = album.get(name)
        except Exception:
            value = getattr(album, name, None)
        try:
            if value not in (None, "", 0, "0"):
                return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _border_colour(img):
    """The average colour of `img`'s outermost pixels (every 4th): what padding it
    to square is filled with, so the bars continue the sleeve's own edge."""
    w, h = img.size
    edge = ([img.getpixel((x, y)) for x in range(0, w, 4) for y in (0, h - 1)]
            + [img.getpixel((x, y)) for y in range(0, h, 4) for x in (0, w - 1)])
    return tuple(sum(p[i] for p in edge) // len(edge) for i in range(3))


def square_image(path, min_edge, floor):
    """Make the image file at `path` square, in place: one whose long side is
    under `min_edge` is first upscaled until it reaches it (Lanczos, proportions
    kept), then the image is padded to square on its border colour. Returns
    (size, padded, upscaled), or None when the short side is under `floor` or
    the file can't be read or written (it is refused)."""
    from beets import util
    from PIL import Image, ImageOps

    try:
        with Image.open(util.syspath(path)) as im:
            fmt = im.format
            # The saved copy has no EXIF: a photo's orientation goes into the pixels.
            img = ImageOps.exif_transpose(im).convert("RGB")
    except Exception:
        return None
    w, h = img.size
    if min(w, h) < floor:
        return None
    padded = upscaled = False
    # Padded, the square is the long side: only that has to reach `min_edge`.
    if min_edge and max(w, h) < min_edge:
        scale = min_edge / max(w, h)
        img = img.resize((round(w * scale), round(h * scale)), Image.LANCZOS)
        w, h = img.size
        upscaled = True
    if w != h:
        side = max(w, h)
        canvas = Image.new("RGB", (side, side), _border_colour(img))
        canvas.paste(img, ((side - w) // 2, (side - h) // 2))
        img = canvas
        padded = True
    if padded or upscaled:
        # Kept in its own format: fetchart named the download by it (.png, .webp).
        try:
            img.save(util.syspath(path), format=fmt if fmt in ("PNG", "WEBP") else "JPEG",
                     quality=92)
        except Exception:
            return None  # a half-written file: refused, so fetchart moves on
    return img.size, padded, upscaled


def shaped_candidate_class(module, floor=150):
    """A fetchart Candidate for a Discogs image (exact release, or a checked
    search): its download is made square (padded, a small one upscaled to
    fetchart's `minwidth` first) before fetchart's own checks, so those pass
    whatever shape Discogs has. Discogs serves photos and scans of sleeves,
    LP shots and die-cut 12"s; for every other source an odd shape still means
    a back cover or a gatefold, so they keep `enforce_ratio`."""
    Candidate, ImageAction = module.Candidate, module.ImageAction

    class ShapedCandidate(Candidate):
        _fastart_shapes = True
        _fastart_shaped = False
        _fastart_refused = False
        _fastart_padded = False
        _fastart_upscaled = False

        def validate(self, plugin, skip_check_for=None):
            if self.path and not self._fastart_shaped:
                self._fastart_shaped = True
                shaped = square_image(self.path, plugin.minwidth or 0, floor)
                if shaped is None:
                    self._fastart_refused = True
                else:
                    self.size, self._fastart_padded, self._fastart_upscaled = shaped
            if self._fastart_refused:
                self._check = ImageAction.BAD
                return self._check
            return super().validate(plugin, skip_check_for)

    return ShapedCandidate


def _discogs_name(text):
    """A Discogs artist name without its disambiguation ("Artist (2)") or the
    variant-name asterisk."""
    return re.sub(r"\s*\(\d+\)$", "", (text or "").strip().rstrip("*")).strip()


def _discogs_tracks(release):
    """A Discogs release's track count: an "index" entry (a suite, a medley)
    counts its sub-tracks, as beets' discogs plugin imports them."""
    count = 0
    for t in (release.data or {}).get("tracklist", []):
        kind = t.get("type_", "track")
        if kind == "track":
            count += 1
        elif kind == "index":
            count += len(t.get("sub_tracks") or [])
    return count


def custom_sources(module, max_distance, itunes_request=None, countries=("us",),
                   max_storefronts=1, discogs=None, mb_root=None, discogs_floor=150):
    """fastart's own art sources, as fetchart source classes by ID.

    - upc: the album's barcode looked up on Deezer (one catalogue, every country)
      and in the iTunes store of its release country and the US: an exact ID that
      neither needs nor trusts a name search. The answer's names are still checked
      (a barcode maps an old edition to its remaster, "Nevermind (Remastered)").
    - discogs: the primary image of the album's Discogs release, by the
      `discogs_albumid` MusicBrainz links it to (or Discogs matched).
    - deezer: Deezer's album search, checked as iTunes' results are.
    - mbsearch: for an album without a MusicBrainz release group (Deezer or
      Discogs matched it), the mirror is searched for its release group and Cover
      Art Archive asked for that group's front cover.
    - discogssearch: for an album without a Discogs release ID, a Discogs release
      search, checked by name and then by the release's own track count. Up to
      four Discogs requests an album: put it last.
    Both Discogs sources' images are made square (shaped_candidate_class).
    """
    import requests

    Remote = module.RemoteArtSource
    Match = module.MetadataMatch
    Shaped = shaped_candidate_class(module, discogs_floor)

    class Upc(Remote):
        NAME = "Barcode (Deezer, iTunes)"
        ID = "upc"

        def get(self, album, plugin, paths):
            barcode = _barcode(album)
            if not (barcode and album.albumartist and album.album):
                return
            n_items = getattr(album, "_fastart_n_items", None)
            try:
                data = _deezer_get(self._log, f"{DEEZER_API}/album/upc:{barcode}").json()
            except (requests.RequestException, ValueError) as exc:
                self._log.debug("upc: Deezer lookup failed: {}", exc)
                data = None
            if isinstance(data, dict) and "error" not in data:
                for url in rank_deezer([data], album.albumartist, album.album, n_items,
                                       max_distance):
                    yield self._candidate(url=url, match=Match.EXACT)
            send = itunes_request or self.request
            for country in storefronts(album, ("us",), 2):
                try:
                    response = send(ITUNES_LOOKUP, params={
                        "upc": barcode, "entity": "album", "country": country})
                    if response.status_code == 429:
                        return
                    response.raise_for_status()
                    results = [r for r in response.json().get("results", [])
                               if r.get("wrapperType") == "collection"]
                except (requests.RequestException, ValueError, AttributeError) as exc:
                    self._log.debug("upc: iTunes lookup failed: {}", exc)
                    continue
                urls = rank_itunes(results, album.albumartist, album.album, n_items,
                                   max_distance)
                for url in urls:
                    yield self._candidate(url=url.replace("100x100bb", "1200x1200bb"),
                                          match=Match.EXACT)
                if urls:
                    return

    class Discogs(Remote):
        NAME = "Discogs (release id)"
        ID = "discogs"

        @classmethod
        def available(cls, log, config):
            return discogs is not None

        def get(self, album, plugin, paths):
            release_id = _flex_int(album, "discogs_albumid", "discogs_album_id")
            client = discogs() if discogs else None
            if not (release_id and client):
                return
            try:
                from discogs_client import Release
                images = Release(client, {"id": release_id}).images or []
            except Exception as exc:  # discogs_client raises its own HTTP errors
                self._log.debug("discogs: release {} failed: {}", release_id, exc)
                return
            primary = [i for i in images if i.get("type") == "primary" and i.get("uri")]
            for image in primary[:1]:
                yield Shaped(self._log, self.ID, url=image["uri"], match=Match.EXACT)

    class DiscogsSearch(Remote):
        NAME = "Discogs (search)"
        ID = "discogssearch"

        @classmethod
        def available(cls, log, config):
            return discogs is not None

        def get(self, album, plugin, paths):
            if _flex_int(album, "discogs_albumid", "discogs_album_id"):
                return  # the release-ID source has asked already
            client = discogs() if discogs else None
            if not (client and album.albumartist and album.album):
                return
            try:
                from discogs_client import Release
                results = list(client.search(type="release", artist=album.albumartist,
                                             release_title=album.album).page(1))[:15]

                def split(result):  # a search result's title: "Artist - Title"
                    artist, _, title = result.data.get("title", "").partition(" - ")
                    return _discogs_name(artist), title.strip()

                named = rank_matches(results, album.albumartist, album.album, None,
                                     max_distance, lambda r: split(r)[0],
                                     lambda r: split(r)[1], lambda r: None, lambda r: r.id)
            except Exception as exc:  # discogs_client raises its own HTTP errors
                self._log.debug("discogssearch: {} - {} failed: {}", album.albumartist,
                                album.album, exc)
                return
            checked = []
            for _id, result in named[:3]:
                try:
                    release = Release(client, {"id": result.id})
                    primary = [i for i in (release.images or [])
                               if i.get("type") == "primary" and i.get("uri")]
                    if primary:
                        checked.append({"artist": split(result)[0], "title": release.title,
                                        "tracks": _discogs_tracks(release),
                                        "uri": primary[0]["uri"]})
                except Exception as exc:
                    # A 429 on the second release keeps the first one checked.
                    self._log.debug("discogssearch: release {} failed: {}", result.id, exc)
                    break
            fits = rank_matches(checked, album.albumartist, album.album,
                                getattr(album, "_fastart_n_items", None), max_distance,
                                lambda c: c["artist"], lambda c: c["title"],
                                lambda c: c["tracks"], lambda c: c["uri"])
            for url, _ in fits[:1]:
                yield Shaped(self._log, self.ID, url=url, match=Match.EXACT)

    class Deezer(Remote):
        NAME = "Deezer (search)"
        ID = "deezer"

        def get(self, album, plugin, paths):
            if not (album.albumartist and album.album):
                return
            query = f'artist:"{album.albumartist}" album:"{album.album}"'
            try:
                data = _deezer_get(self._log, f"{DEEZER_API}/search/album",
                                   {"q": query, "limit": 25}).json()
                results = data.get("data", []) if isinstance(data, dict) else []
            except (requests.RequestException, ValueError) as exc:
                self._log.debug("deezer: search failed: {}", exc)
                return
            for url in rank_deezer(results, album.albumartist, album.album,
                                   getattr(album, "_fastart_n_items", None),
                                   max_distance)[:2]:
                yield self._candidate(url=url, match=Match.EXACT)

    class MBSearch(Remote):
        NAME = "MusicBrainz search, then Cover Art Archive"
        ID = "mbsearch"

        @classmethod
        def available(cls, log, config):
            return bool(mb_root)

        def get(self, album, plugin, paths):
            if album.mb_releasegroupid or not (album.albumartist and album.album):
                return
            def lucene(text):
                return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", text)
            query = (f'releasegroup:"{lucene(album.album)}" AND '
                     f'artist:"{lucene(album.albumartist)}"')
            try:
                data = self.request(f"{mb_root}/release-group", params={
                    "query": query, "fmt": "json", "limit": 10}).json()
            except (requests.RequestException, ValueError) as exc:
                self._log.debug("mbsearch: search failed: {}", exc)
                return
            groups = data.get("release-groups", []) if isinstance(data, dict) else []
            size = plugin.maxwidth if plugin.maxwidth in (250, 500, 1200) else None
            front = f"front-{size}" if size else "front"
            ranked = rank_matches(
                groups, album.albumartist, album.album, None, max_distance,
                lambda g: "".join(c.get("name", "") + c.get("joinphrase", "")
                                  for c in g["artist-credit"]),
                lambda g: g["title"], lambda g: None,
                lambda g: f"{CAA}/release-group/{g['id']}/{front}")
            for url, _ in ranked[:2]:
                yield self._candidate(url=url, match=Match.FALLBACK)

    return {cls.ID: cls for cls in (Upc, Discogs, Deezer, MBSearch, DiscogsSearch)}


def build_sources(fetchart, module, spec, custom):
    """fetchart source instances for `spec` (fetchart's own `sources:` syntax:
    a name, or {name: matching criterion}), fastart's own sources included.
    Names that are unknown, or sources that are unavailable (a missing key), are
    logged and left out."""
    by_id = {cls.ID: cls for cls in module.ART_SOURCES}
    by_id.update(custom)
    built = []
    for entry in spec:
        if isinstance(entry, dict):
            (name, criterion), = entry.items()
        else:
            name, criterion = str(entry), None
        cls = by_id.get(name)
        if cls is None:
            fetchart._log.warning("fastart: unknown art source {!r}, left out", name)
            continue
        if criterion and criterion not in cls.VALID_MATCHING_CRITERIA:
            fetchart._log.warning("fastart: art source {} has no criterion {!r}, left out",
                                  name, criterion)
            continue
        if not cls.available(fetchart._log, fetchart.config):
            fetchart._log.warning("fastart: art source {} is not available (a key or "
                                  "plugin missing), left out", name)
            continue
        built.append(cls(fetchart._log, fetchart.config,
                         match_by=[criterion] if criterion else None))
    return built


_IMAGE_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
              "image/bmp": ".bmp", "image/tiff": ".tiff", "image/webp": ".webp"}


def embedded_candidate(plugin, items):
    """A fetchart Candidate for the cover embedded in the first of `items`, when it
    passes fetchart's checks (resized as fetchart would), else None."""
    import mediafile
    from beets import util
    from beetsplug.fetchart import Candidate, ImageAction, MetadataMatch

    if not items:
        return None
    try:
        images = mediafile.MediaFile(util.syspath(items[0].path)).images or []
    except Exception as exc:
        _log.debug("fastart: could not read embedded art: {}", exc)
        return None
    if not images:
        return None
    front = next((i for i in images if i.type == mediafile.ImageType.front), images[0])
    if not front.data:
        return None
    path = util.get_temp_filename(__name__, suffix=_IMAGE_EXT.get(front.mime_type, ".jpg"))
    with open(util.syspath(path), "wb") as fh:
        fh.write(front.data)
    candidate = Candidate(plugin._log, source_name="embedded", path=path,
                          match=MetadataMatch.EXACT)
    if candidate.validate(plugin) == ImageAction.BAD:
        util.remove(path)
        return None
    candidate.resize(plugin)
    return candidate


def record_art(album, candidate):
    """Note on `album` how its cover was found (`art_match`), and, for a Discogs
    image made square, that it was padded (`art_padded`) or upscaled
    (`art_upscaled`): `beet ls -a art_padded:1` lists them."""
    album["art_match"] = art_match(candidate)
    for flag in ("padded", "upscaled"):
        if getattr(candidate, f"_fastart_{flag}", False):
            album[f"art_{flag}"] = 1
        elif f"art_{flag}" in album:
            del album[f"art_{flag}"]  # a new cover: the old one's shaping is gone


def art_match(candidate):
    """How `candidate` was found, for the album's `art_match` field."""
    from beetsplug.fetchart import MetadataMatch

    source = candidate.source_name
    if source == "coverart":
        return "release" if candidate.match == MetadataMatch.EXACT else "release-group"
    return {"embedded": "embedded", "itunes": "itunes-validated",
            "lastfm": "lastfm-validated", "spotify": "spotify-id",
            "cover_art_url": "matched-source", "upc": "barcode",
            "discogs": "discogs-id", "discogssearch": "discogs-search",
            "deezer": "deezer-validated",
            "mbsearch": "mb-search", "amazon": "amazon-asin",
            "fanarttv": "fanart-release-group",
            "wikipedia": "wikipedia"}.get(source, source)


# ------------------------------------------------------- overlapping the fetch


def _submit(pool, fn, *args):
    """pool.submit, run in a copy of the caller's context. beets 2.14 expands the
    library's relative paths through a ContextVar (beets.context's music_dir),
    and a pool thread starts with an empty context: there an item's path came
    back relative, so reading its embedded art failed with ENOENT."""
    return pool.submit(contextvars.copy_context().run, fn, *args)


class Pending:
    """Stands in for a candidate in fetchart's `art_candidates` until it's known."""

    def __init__(self, future):
        self.future = future

    def __bool__(self):
        return True


class Candidates(dict):
    """fetchart's `art_candidates`, resolving a Pending when assign_art asks."""

    def __init__(self, validated):
        super().__init__()
        self._validated = validated
        self._lock = threading.Lock()
        #: album id -> its import task, for EmbedAtWrite.
        self._by_album = {}
        #: Called with the album id when a fetch is registered (EmbedAtWrite).
        self.on_register = None

    def __setitem__(self, task, value):
        dict.__setitem__(self, task, value)
        album_id = getattr(getattr(task, "album", None), "id", None)
        if album_id is not None:
            with self._lock:
                self._by_album[album_id] = task
            if self.on_register is not None:
                self.on_register(album_id)

    def ready(self, album_id):
        """The cover fetched for that album, once its fetch has finished: None
        while it's still going, and when there is none. Never waits."""
        with self._lock:
            task = self._by_album.get(album_id)
        if task is None:
            return None
        value = dict.get(self, task)
        if isinstance(value, Pending):
            future = value.future
            if not future.done() or future.cancelled():
                return None
            try:
                value = future.result()
            except Exception:
                return None
        return value

    def finished(self, album_id):
        """Whether that album has no fetch still going (none was started, or
        it has finished)."""
        with self._lock:
            task = self._by_album.get(album_id)
        if task is None:
            return True
        value = dict.get(self, task)
        return not (isinstance(value, Pending) and not value.future.done())

    def _resolve(self, task):
        value = dict.get(self, task)
        if isinstance(value, Pending):
            with _timing_span("wait"):
                value = value.future.result()
            if value is None:
                dict.pop(self, task)
                self._forget(task)
                return None
            dict.__setitem__(self, task, value)
        if value is not None:
            mark_reembed(task.album, value)
            if self._validated:
                # Stored by fetchart's _set_art, which stores the album.
                record_art(task.album, value)
        return value

    def __contains__(self, task):
        return dict.__contains__(self, task) and self._resolve(task) is not None

    def pop(self, task, *default):
        if task in self:
            self._forget(task)
            return dict.pop(self, task)
        self._forget(task)
        if default:
            return default[0]
        raise KeyError(task)

    def _forget(self, task):
        album_id = getattr(getattr(task, "album", None), "id", None)
        with self._lock:
            if self._by_album.get(album_id) is task:
                del self._by_album[album_id]

    def drain(self):
        """Forget every entry, deleting the downloads nobody will place."""
        from beets import util

        for value in list(self.values()):
            if isinstance(value, Pending):
                if not value.future.done() or value.future.cancelled():
                    continue
                try:
                    value = value.future.result()
                except Exception:
                    continue
            path = getattr(value, "path", None)
            if path and getattr(value, "source_name", "") != "filesystem":
                try:
                    util.remove(path)
                except Exception:
                    pass
        self.clear()
        with self._lock:
            self._by_album.clear()


class Overlap:
    """Runs fetchart's art_for_album on a pool while an import is going."""

    def __init__(self, fetchart, workers, embedded, validated, prefer_width=0):
        self.fetchart = fetchart
        self.inner = fetchart.art_for_album
        if prefer_width:
            self.inner = functools.partial(best_art, fetchart, prefer_width=prefer_width)
        self.prefer_width = prefer_width
        self.workers = workers
        self.embedded = embedded
        self.importing = False
        self.pool = None
        self.candidates = Candidates(validated)

    def install(self):
        self.candidates.update(self.fetchart.art_candidates)
        self.fetchart.art_candidates = self.candidates
        self.fetchart.art_for_album = self.art_for_album

    def start(self):
        self.importing = True
        if self.workers > 0 and self.pool is None:
            self.pool = ThreadPoolExecutor(self.workers, thread_name_prefix="fastart")

    def stop(self):
        self.importing = False
        pool, self.pool = self.pool, None
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        self.candidates.drain()

    def art_for_album(self, album, paths, local_only=False):
        importing = self.importing
        if importing:
            _count("albums")
        items = None
        if importing or self.embedded:
            try:
                items = list(album.items())
            except Exception:
                items = None
        held = None
        if self.embedded and items:
            # On this thread: the files move as soon as the stage returns.
            try:
                candidate = embedded_candidate(self.fetchart, items)
            except Exception as exc:
                self.fetchart._log.warning("fastart: embedded art of {} - {}: {}",
                                           album.albumartist, album.album, exc)
                candidate = None
            if candidate is not None:
                if not self._small(candidate):
                    if importing:
                        _count("embedded")
                    return candidate
                held = candidate
        n_items = len(items) if items is not None else None
        if self.pool is None:
            # The checked sources read the track count from here (tracks_fit),
            # inline as on the pool.
            album._fastart_n_items = n_items
            return (self._fetch(album, paths, local_only, held) if importing
                    else self._inner(album, paths, local_only, held))
        snapshot = album.copy()
        snapshot._fastart_n_items = n_items
        return Pending(_submit(self.pool, self._fetch, snapshot,
                               list(paths) if paths else paths, local_only, held))

    def _small(self, candidate):
        """True for a cover not known to be `prefer_width` wide: it is only held,
        and the sources are asked for a bigger one, as best_art does."""
        if not self.prefer_width:
            return False
        width = min(candidate.size) if getattr(candidate, "size", None) else None
        return not (width and width >= self.prefer_width)

    def _inner(self, album, paths, local_only, held=None):
        if held is None:
            return self.inner(album, paths, local_only)
        # Only set with prefer_width, so self.inner is best_art.
        return self.inner(album, paths, local_only, held=held,
                          held_source=_EMBEDDED_SOURCE)

    def batch_fetch_art(self, lib, albums, force, quiet):
        """fetchart's batch_fetch_art (`beet fetchart`, importguard's art repair),
        with `workers` albums fetched at a time; art is placed, and the outcome
        printed, in the albums' order. An album no source had art for is stamped
        `art_tried` (unix time), so a backfill can leave it alone for a while."""
        from collections import deque

        from beets import ui, util

        colorize = getattr(ui, "colorize", lambda _style, text: text)

        def needs_art(album):
            return not (album.artpath and not force
                        and os.path.isfile(util.syspath(album.artpath)))

        pending = deque()
        albums = iter(albums)
        with ThreadPoolExecutor(max(1, self.workers),
                                thread_name_prefix="fastart-batch") as pool:
            def submit_next():
                for album in albums:
                    if needs_art(album):
                        paths = None if force else [album.path]
                        pending.append((album, _submit(pool, self._batch_one, album, paths)))
                        return True
                    if not quiet:
                        ui.print_(f"{album}: {colorize('text_highlight_minor', 'has album art')}")
                return False

            while len(pending) < 2 * max(1, self.workers) and submit_next():
                pass
            while pending:
                album, future = pending.popleft()
                candidate = future.result()
                if candidate:
                    record_art(album, candidate)
                    mark_reembed(album, candidate)
                    if self.fetchart._set_art(album, candidate):
                        message = colorize("text_success", "found album art")
                    else:
                        message = colorize("text_error", "error writing album art")
                else:
                    album["art_tried"] = int(time.time())
                    album.store()
                    message = colorize("text_error", "no art found")
                ui.print_(f"{album}: {message}")
                submit_next()

    def _batch_one(self, album, paths):
        try:
            items = list(album.items())
        except Exception:
            items = []
        album._fastart_n_items = len(items) or None
        held = None
        if self.embedded and items:
            try:
                candidate = embedded_candidate(self.fetchart, items)
            except Exception:
                candidate = None
            if candidate is not None:
                if not self._small(candidate):
                    return candidate
                held = candidate
        return self._fetch(album, paths, False, held)

    def _fetch(self, album, paths, local_only, held=None):
        with _timing_span("fetch") as frame:
            try:
                candidate = self._inner(album, paths, local_only, held)
            except Exception as exc:
                if held is not None:
                    # best_art keeps a held cover through a source's failure;
                    # this is for anything that fails outside a source.
                    self.fetchart._log.warning(
                        "fastart: looking for a bigger cover for {} - {} failed, "
                        "keeping the embedded one: {}: {}", album.albumartist,
                        album.album, type(exc).__name__, exc)
                    candidate = held
                    _count("embedded")
                    _note(frame, source=candidate.source_name, match=art_match(candidate))
                    return candidate
                _count("failed")
                self.fetchart._log.warning("fastart: art fetch for {} - {} failed, "
                                           "imported without art: {}: {}",
                                           album.albumartist, album.album,
                                           type(exc).__name__, exc)
                _note(frame, source=None, error=type(exc).__name__)
                return None
            if held is not None:
                _count("embedded" if candidate is held else "embedded_replaced")
                if candidate is not None and candidate is not held:
                    candidate._fastart_reembed = True
            if candidate is None:
                _count("no_art")
                _note(frame, source=None)
            else:
                _note(frame, source=candidate.source_name, match=art_match(candidate))
            return candidate


# --------------------------------------------------- the cover in the tag write


class _AlbumEmbed:
    """One album's cover, while its tracks are written."""

    def __init__(self, image, keep_existing):
        self.image = image                  # dropped once the files are done
        self.keep_existing = keep_existing  # embedart's ifempty applies
        self.sent = set()                   # item ids being written with it
        self.refused = set()                # ...whose write failed with it
        self.done = set()                   # ...written, or keeping their own
        self.counted = False                # in albums_embedded_at_write


class EmbedAtWrite:
    """Puts the album's cover into the files stage's tag write (see 8.)."""

    def __init__(self, candidates, embedart):
        self.candidates = candidates
        self.embedart = embedart
        self._lock = threading.Lock()
        self._albums = {}  # album id -> _AlbumEmbed, or None: embedart's job
        # A new fetch for an album id starts that album afresh: a deleted
        # album's id can be reused within one import.
        candidates.on_register = self.forget

    @staticmethod
    def applies(embedart):
        """Whether embedart's settings are ones this mirrors exactly."""
        cfg = embedart.config
        return (bool(cfg["auto"].get(bool))
                and not cfg["compare_threshold"].get(int)
                and not cfg["clearart_on_import"].get(bool))

    def _decide(self, album_id):
        """The album's _AlbumEmbed; None: embedart's job; False: not known yet."""
        from beets import util
        from beetsplug._utils import art

        if not self.candidates.finished(album_id):
            return False
        candidate = self.candidates.ready(album_id)
        if candidate is None or not getattr(candidate, "path", None):
            return None
        maxwidth = self.embedart.config["maxwidth"].get(int)
        path = candidate.path
        try:
            # As embedart's process_album does: its maxwidth, quality 0.
            if maxwidth:
                path = art.resize_image(self.embedart._log, path, maxwidth, 0)
            image = art.mediafile_image(path, maxwidth)
        except Exception as exc:
            _log.debug("fastart: cover not embedded at write: {}", exc)
            return None
        finally:
            if path != candidate.path:
                try:
                    util.remove(path)
                except Exception:
                    pass
        if image.mime_type not in ("image/jpeg", "image/png"):
            return None  # embedart refuses these too
        keep = (self.embedart.config["ifempty"].get(bool)
                and not getattr(candidate, "_fastart_reembed", False))
        return _AlbumEmbed(image, keep)

    def _album(self, album_id):
        with self._lock:
            state = self._albums.get(album_id, False)
        if state is False:
            state = self._decide(album_id)
            if state is False:
                return None  # still fetching: embedart's job for this track
            with self._lock:
                state = self._albums.setdefault(album_id, state)
        return state

    def on_write(self, item, tags, path=None):
        if "images" in tags:
            return  # an embed of its own: embedart's, importguard's
        if path is not None and path != item.path:
            return  # a copy elsewhere (convert's): not the library file
        album_id = getattr(item, "album_id", None)
        if not album_id:
            return
        state = self._album(album_id)
        if state is None or state.image is None or item.id in state.refused:
            return
        if state.keep_existing:
            from beetsplug._utils import art

            if art.get_art(self.embedart._log, item):
                state.done.add(item.id)  # embedart's ifempty keeps it too
                return
        tags["images"] = [state.image]
        state.sent.add(item.id)

    def on_after_write(self, item):
        with self._lock:
            state = self._albums.get(getattr(item, "album_id", None))
        if state and item.id in state.sent:
            state.sent.discard(item.id)
            state.done.add(item.id)
            _count("tracks_embedded_at_write")
            if not state.counted:
                # Counted on its first track actually written with it, not when
                # decided: under ifempty every track may keep its own.
                state.counted = True
                _count("albums_embedded_at_write")

    def drop_cover(self, item):
        """The write that carried the cover failed: True if it did carry it,
        and then the retry goes without it (embedart is left to try, as
        before this plugin). False: not ours, let the error through."""
        with self._lock:
            state = self._albums.get(getattr(item, "album_id", None))
        if not state or item.id not in state.sent:
            return False
        state.sent.discard(item.id)
        state.refused.add(item.id)
        return True

    def forget(self, album_id):
        with self._lock:
            self._albums.pop(album_id, None)

    def files_done(self, album_id):
        """The album's files are written: its cover's bytes are not needed."""
        with self._lock:
            state = self._albums.get(album_id)
        if state:
            state.image = None

    def covers(self, album):
        """True when every track of `album` got the cover at write, or kept
        its own under ifempty: embedding it again would change nothing."""
        with self._lock:
            state = self._albums.get(album.id)
        if not state or not state.done:
            return False
        try:
            ids = {item.id for item in album.items()}
        except Exception:
            return False
        return bool(ids) and ids <= state.done

    def clear(self):
        with self._lock:
            self._albums.clear()


#: The EmbedAtWrite of the running import, for the embed_album guard.
_embedder = None


def guard_item_write(item_cls):
    """A tag write that fails while carrying the cover is tried once more
    without it, so the tags still land. Before this plugin the tags and the
    cover were two writes, and a file that refused the image still got its
    tags. Covers whatever raises (mediafile.update runs outside beets' own
    WriteError handling)."""
    orig = item_cls.write
    if getattr(orig, "_fastart", False):
        return

    @functools.wraps(orig)
    def write(self, *args, **kwargs):
        try:
            return orig(self, *args, **kwargs)
        except Exception as exc:
            embedder = _embedder
            if embedder is None or not embedder.drop_cover(self):
                raise
            _log.warning("fastart: {} refused the cover with its tags ({}); "
                         "writing the tags alone", self, exc)
            return orig(self, *args, **kwargs)

    write._fastart = True
    item_cls.write = write


def guard_embed_album(art_module):
    """Make art.embed_album (embedart's art_set handler, fastart's re-embed)
    skip an album whose tracks all got the cover at write."""
    orig = art_module.embed_album
    if getattr(orig, "_fastart", False):
        return

    @functools.wraps(orig)
    def embed_album(log, album, *args, **kwargs):
        embedder = _embedder
        if embedder is not None and embedder.covers(album):
            log.debug("fastart: {} already has its cover in every track", album)
            return None
        return orig(log, album, *args, **kwargs)

    embed_album._fastart = True
    art_module.embed_album = embed_album


def mark_reembed(album, candidate):
    """Flag `album` for FastArt._art_set when `candidate` replaced a small
    embedded cover: embedart with `ifempty` would leave the small one in the
    files."""
    if getattr(candidate, "_fastart_reembed", False):
        album._fastart_reembed = True


class _EmbeddedSource:
    """best_art's `held_source` for a held embedded cover: its cleanup deletes
    the temp copy embedded_candidate wrote."""

    ID = "embedded"

    @staticmethod
    def cleanup(candidate):
        from beets import util

        if candidate.path:
            try:
                util.remove(candidate.path)
            except Exception:
                pass


_EMBEDDED_SOURCE = _EmbeddedSource()


def _shaped(candidate):
    """Whether `candidate` is a Discogs image fastart padded or upscaled."""
    return bool(getattr(candidate, "_fastart_padded", False)
                or getattr(candidate, "_fastart_upscaled", False))


def best_art(fetchart, album, paths, local_only=False, prefer_width=0,
             held=None, held_source=None):
    """fetchart's art_for_album, but a fitting cover narrower than
    `prefer_width` is only held: the remaining sources are asked for a bigger
    one (each source's first fitting cover), and the small one is used only if
    none has it. An exact ID source can have just a 600px scan where a checked
    search finds the 1200px original (2026-10-10 drive: Louise, Bowie's Low).
    `held`/`held_source`: a small cover already found (the embedded one), held
    from the start; `held_source.cleanup` drops it if a bigger one turns up."""
    from beetsplug.fetchart import ImageAction

    for source in fetchart.sources:
        if local_only and source.LOC != "local":
            continue
        candidate = None
        try:
            for candidate in source.get(album, fetchart, paths):
                source.fetch_image(candidate, fetchart)
                if candidate.validate(fetchart) == ImageAction.BAD:
                    source.cleanup(candidate)
                    continue
                # A padded or upscaled Discogs image's size is the shaping's: it
                # is only held, so a later source's real cover still wins.
                width = (min(candidate.size) if candidate.size and not _shaped(candidate)
                         else None)
                if not prefer_width or (width and width >= prefer_width):
                    if held is not None:
                        # Dropped before its cleanup: a cleanup that raises must
                        # not leave a removed file held for the end.
                        old, old_source, held, held_source = held, held_source, None, None
                        old_source.cleanup(old)
                    candidate.resize(fetchart)
                    return candidate
                if held is None:
                    held, held_source = candidate, source
                elif _shaped(held) and not _shaped(candidate):
                    old, old_source, held, held_source = held, held_source, candidate, source
                    old_source.cleanup(old)  # a real small cover over a shaped one
                else:
                    source.cleanup(candidate)
                break  # this source's best fit is small: try the next source
        except Exception as exc:
            if candidate is not None and candidate is not held:
                try:
                    source.cleanup(candidate)  # its fetched temp file
                except Exception:
                    pass
            if held is None:
                raise
            # A later source failing must not cost the album the cover already held.
            fetchart._log.warning("fastart: art source {} failed for {} - {} ({}: {}); "
                                  "keeping the cover already found",
                                  getattr(source, "ID", source),
                                  getattr(album, "albumartist", None),
                                  getattr(album, "album", None), type(exc).__name__, exc)
    if held is not None:
        held.resize(fetchart)
    return held


def _beets_temp_dir():
    import tempfile
    return os.path.join(tempfile.gettempdir(), "beets")


def drop_resized_originals(candidate_cls, temp_dir=None):
    """Make Candidate._resize delete the download it replaced.

    fetchart's _resize points the candidate at the resized copy and leaves the
    original download in beets' temp dir: one stray file per cover over
    `maxwidth` (a 1425px cover left 441 KB per run on the 2026-10-10 drive).
    Only files inside beets' own temp dir are deleted, never an image from the
    album's folder."""
    orig = candidate_cls._resize
    if getattr(orig, "_fastart", False):
        return
    base = os.path.normcase(os.path.abspath(temp_dir or _beets_temp_dir())) + os.sep

    def _resize(self, *args, **kwargs):
        before = self.path
        orig(self, *args, **kwargs)
        if not before or self.path == before:
            return
        old = os.fsdecode(before)
        if os.path.normcase(os.path.abspath(old)).startswith(base):
            try:
                os.remove(old)
            except OSError:
                pass

    _resize._fastart = True
    candidate_cls._resize = _resize


# ----------------------------------------------------------------- install


def fetchart_shape(fetchart_module, plugin):
    """Raise unless fetchart is the shape this plugin was written for (beets 2.14.1):
    its import stage and listener go through `art_for_album` and `art_candidates`,
    its requests through the module's `_logged_get`."""
    cls = type(plugin)
    stage = set(cls.fetch_art.__code__.co_names)
    assign = set(cls.assign_art.__code__.co_names)
    if not {"art_for_album", "art_candidates"} <= stage:
        raise AttributeError("fetchart's fetch_art no longer uses art_for_album/art_candidates")
    if not {"art_candidates", "pop"} <= assign:
        raise AttributeError("fetchart's assign_art no longer pops art_candidates")
    if not isinstance(plugin.art_candidates, dict):
        raise AttributeError("fetchart's art_candidates is not a dict")
    if "_logged_get" not in fetchart_module.RequestMixin.request.__code__.co_names:
        raise AttributeError("fetchart's requests no longer go through _logged_get")
    getattr(fetchart_module.Candidate, "_resize")
    for name in ("validate", "resize"):
        getattr(fetchart_module.Candidate, name)
    getattr(fetchart_module, "ImageAction").BAD
    for name in ("API_URL",):
        getattr(fetchart_module.ITunesStore, name)
    for name in ("API_URL", "SIZES"):
        getattr(fetchart_module.LastFM, name)
    getattr(fetchart_module.CoverArtArchive, "VALID_THUMBNAIL_SIZES")
    for name in ("ART_SOURCES", "RemoteArtSource", "MetadataMatch", "Amazon", "Wikipedia"):
        getattr(fetchart_module, name)
    for name in ("URL", "INDICES"):
        getattr(fetchart_module.Amazon, name)
    if 'regex(?name, "{album}", "i")' not in fetchart_module.Wikipedia.SPARQL_QUERY:
        raise AttributeError("fetchart's Wikipedia query is not the one fastart rewrites")


def _musicbrainz_root():
    """The /ws/2 root of the MusicBrainz server beets is configured for."""
    from beets import config
    try:
        host = config["musicbrainz"]["host"].as_str()
        https = config["musicbrainz"]["https"].get(bool)
    except Exception:
        return None
    if not host:
        return None
    return f"{'https' if https else 'http'}://{host}/ws/2"


def _tag_write_hooks(owner):
    """`write`/`after_write` listeners for `owner`, on a plugin object of their
    own. Embedding a cover writes the files, so these events fire INSIDE
    fastart's own art_set listener (the re-embed), and beets asserts that a
    plugin's listener is never entered while another of its listeners runs.
    Defined in here, not at module level, so beets' loader doesn't take it for
    the plugin."""

    class FastArtTags(BeetsPlugin):
        pass

    hooks = FastArtTags("fastart_tags")
    hooks.register_listener("write", owner._write)
    hooks.register_listener("after_write", owner._after_write)
    return hooks


class FastArt(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({
            "workers": 8,
            "embedded": True,
            "validate": True,
            "max_distance": 0.15,
            "itunes_proxy": "",
            "itunes_lanes": 13,
            "itunes_direct_lane": True,
            "itunes_per_minute": 20,
            "caa_direct": True,
            # Empty: fetchart's own `sources`. Else the order to ask, in
            # fetchart's syntax, fastart's own sources (upc, discogs, deezer,
            # mbsearch) included.
            "sources": [],
            "itunes_countries": ["us", "gb", "de", "fr", "jp", "br", "it", "es",
                                 "nl", "se"],
            "itunes_max_storefronts": 6,
            # A fitting cover narrower than this (px) is held while the other
            # sources are asked for a bigger one. 0 = the first fitting cover.
            "prefer_width": 1000,
            "host_failures": 3,
            "host_cooldown": 300,
            "embed_at_write": True,
            # A Discogs image's short side under this (px) is refused; one whose
            # long side is under fetchart's minwidth is upscaled (see 9.).
            "discogs_min_edge": 150,
        })
        self.overlap = None
        self.embedder = None
        self.register_listener("pluginload", self._install)
        self.register_listener("import_begin", self._import_begin)
        self.register_listener("import", self._report)
        self.register_listener("cli_exit", self._cli_exit)
        self.register_listener("art_set", self._art_set)
        self.register_listener("import_task_files", self._task_files)
        self._tag_hooks = _tag_write_hooks(self)

    def _install(self, **_kwargs):
        from beets import plugins

        fetchart = next((p for p in plugins.find_plugins() if p.name == "fetchart"), None)
        if fetchart is None:
            self._log.warning("fastart: fetchart is not loaded; nothing to do")
            return
        if getattr(fetchart, "_fastart", False):
            return
        try:
            module = importlib.import_module("beetsplug.fetchart")
            fetchart_shape(module, fetchart)
        except (ImportError, AttributeError) as exc:
            self._log.warning("fastart: not installed, this fetchart differs from the "
                              "one it was written for ({})", exc)
            return
        fetchart._fastart = True
        _breaker.failures = max(1, self.config["host_failures"].get(int))
        _breaker.cooldown = float(self.config["host_cooldown"].as_number())
        module._logged_get = logged_get
        drop_resized_originals(module.Candidate)

        validate = self.config["validate"].get(bool)
        caa_direct = self.config["caa_direct"].get(bool)
        max_distance = self.config["max_distance"].as_number()
        countries = self.config["itunes_countries"].as_str_seq()
        max_storefronts = self.config["itunes_max_storefronts"].get(int)
        request = None
        proxy = self.config["itunes_proxy"].as_str().strip()
        if proxy:
            try:
                pool = build_itunes_lanes(proxy, self.config["itunes_lanes"].get(int),
                                          self.config["itunes_direct_lane"].get(bool),
                                          self.config["itunes_per_minute"].get(int))
                request = lane_request(pool)
            except (ImportError, ValueError) as exc:
                self._log.warning("fastart: iTunes lanes not set up ({}); iTunes "
                                  "searches go direct", exc)

        spec = self.config["sources"].get() or []
        if spec:
            discogs_plugin = next((p for p in plugins.find_plugins()
                                   if p.name == "discogs"), None)
            custom = custom_sources(
                module, max_distance, itunes_request=request, countries=countries,
                max_storefronts=max_storefronts,
                discogs=((lambda: getattr(discogs_plugin, "discogs_client", None))
                         if discogs_plugin is not None else None),
                mb_root=_musicbrainz_root(),
                discogs_floor=self.config["discogs_min_edge"].get(int))
            sources = build_sources(fetchart, module, spec, custom)
            if sources:
                fetchart.sources = sources
            else:
                self._log.warning("fastart: no usable source in fastart.sources; "
                                  "keeping fetchart's own")
        for source in fetchart.sources:
            if isinstance(source, module.ITunesStore):
                if validate:
                    source.get = validated_itunes_get(source, max_distance, request,
                                                      countries, max_storefronts)
                elif request is not None:
                    source.request = request
            elif isinstance(source, module.LastFM) and validate:
                source.get = validated_lastfm_get(source, max_distance)
            elif isinstance(source, module.CoverArtArchive) and caa_direct:
                source.get = direct_caa_get(source)
            elif isinstance(source, module.Amazon):
                fix_amazon(source)
            elif isinstance(source, module.Wikipedia) and validate:
                source.get = wikipedia_get(source)
        self._log.debug("fastart: art sources {}",
                        ", ".join(s.description for s in fetchart.sources))

        self.overlap = Overlap(fetchart, max(0, self.config["workers"].get(int)),
                               self.config["embedded"].get(bool), validate,
                               max(0, self.config["prefer_width"].get(int)))
        self.overlap.install()
        fetchart.batch_fetch_art = self.overlap.batch_fetch_art

        embedart = next((p for p in plugins.find_plugins() if p.name == "embedart"), None)
        if (self.config["embed_at_write"].get(bool) and self.overlap.workers > 0
                and embedart is not None):
            if EmbedAtWrite.applies(embedart):
                from beetsplug._utils import art

                from beets.library import Item

                guard_embed_album(art)
                guard_item_write(Item)
                self.embedder = EmbedAtWrite(self.overlap.candidates, embedart)
            else:
                self._log.info("fastart: embedart's compare_threshold or "
                               "clearart_on_import is set; covers are embedded "
                               "after the tags, by embedart")

    def _import_begin(self, **_kwargs):
        global _embedder
        if self.overlap is not None:
            self.overlap.start()
        if self.embedder is not None:
            self.embedder.clear()
            _embedder = self.embedder

    def _write(self, item, tags, path=None, **_kwargs):
        if _embedder is not None and self.overlap is not None and self.overlap.importing:
            try:
                _embedder.on_write(item, tags, path)
            except Exception as exc:  # embedart still embeds it after
                self._log.warning("fastart: cover not added to the tag write: {}", exc)

    def _after_write(self, item, **_kwargs):
        if _embedder is not None:
            _embedder.on_after_write(item)

    def _task_files(self, task, **_kwargs):
        if _embedder is not None:
            album_id = getattr(getattr(task, "album", None), "id", None)
            if album_id is not None:
                _embedder.files_done(album_id)

    def _report(self, **_kwargs):
        global _embedder
        if self.overlap is not None:
            self.overlap.stop()
        if _embedder is not None:
            _embedder.clear()
            _embedder = None
        if not _stats["albums"]:
            return
        self._log.info(
            "fastart: {albums} albums; {embedded} used embedded art, {embedded_replaced} "
            "swapped a small embedded cover for a bigger one, {no_art} found "
            "none, {failed} failed; iTunes: {itunes_searches} searches, "
            "{itunes_rejected} with no fitting result, {itunes_429} answered 429, "
            "{itunes_more_stores} in other stores ({itunes_found_elsewhere} found); "
            "Last.fm: {lastfm_rejected} answers for another album; {host_skips} requests "
            "skipped while their host was failing; covers written with the tags: "
            "{albums_embedded_at_write} albums, {tracks_embedded_at_write} tracks",
            **_stats)

    def _art_set(self, album, **_kwargs):
        """Embed a cover that replaced a small embedded one, whatever embedart's
        `ifempty` says (it keeps the small one: the files have art). Runs after
        embedart's own listener, with embedart's other settings, only when
        embedart would embed at all."""
        if not getattr(album, "_fastart_reembed", False):
            return
        album._fastart_reembed = False
        from beets import plugins, ui

        embedart = next((p for p in plugins.find_plugins() if p.name == "embedart"), None)
        if embedart is None or not embedart.config["auto"] or not ui.should_write():
            return
        if not album.artpath:
            self._log.warning("fastart: {} - {}: no cover file to embed over the "
                              "small embedded one (embedart remove_art_file?)",
                              album.albumartist, album.album)
            return
        from beetsplug._utils import art

        art.embed_album(embedart._log, album, embedart.config["maxwidth"].get(int), True,
                        embedart.config["compare_threshold"].get(int), False)

    def _cli_exit(self, **_kwargs):
        if self.overlap is not None:
            self.overlap.stop()
