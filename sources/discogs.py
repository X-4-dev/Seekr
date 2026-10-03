"""
Discogs source client.

Discogs's /artists/{id}/releases response has patchy format data on
master releases — most items just come through as 'Album'. We do
best-effort sniffing on format names/descriptions for Compilation,
Live, Remix, Mixtape, Soundtrack, Demo, but MusicBrainz remains the
canonical source for release-type classification via the priority
override in db.upsert_albums.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
from concurrent.futures import Future
from typing import Callable, Hashable, Iterable, Iterator, Mapping, Optional

from matching import album_key, normalize_title

from ._lanes import cancel_scope
from .lookupcache import cached_lookup

from . import (
    BaseClient,
    RateLimiter,
    RemoteAlbum,
    RemoteArtistMeta,
    RemoteTrack,
    SourceUnavailable,
    barcode_variants,
)

log = logging.getLogger(__name__)

API_BASE = "https://api.discogs.com"
SOURCE_NAME = "discogs"

# --- Discogs profile markup ------------------------------------------------
#
# Artist profiles come back in Discogs's own bracket markup. We store plain
# text, so the cleaner unwraps what has a readable form and drops the rest:
#   [a=Name] / [l=Label] / [m=...] / [r=...]  -> Name (the = value)
#   [a123] / [l123] / [m123] / [r123]         -> dropped (opaque numeric ref)
#   [url=https://x]text[/url] / [url]x[/url]  -> text / x
#   [b]..[/b], [i]..[/i], [u]..[/u]           -> inner text
_URL_TAG = re.compile(r"\[url(?:=[^\]]*)?\](.*?)\[/url\]", re.I | re.S)
_NAME_REF = re.compile(r"\[[alrm]=([^\]]+)\]", re.I)
_ID_REF = re.compile(r"\[[alrm]\d+\]", re.I)
_FMT_TAG = re.compile(r"\[/?[biu]\]", re.I)
_EXCESS_BLANK = re.compile(r"\n{3,}")


def clean_profile_markup(text: str) -> str:
    """Discogs bracket markup -> plain text (see pattern table above)."""
    text = _URL_TAG.sub(r"\1", text)
    text = _NAME_REF.sub(r"\1", text)
    text = _ID_REF.sub("", text)
    text = _FMT_TAG.sub("", text)
    return _EXCESS_BLANK.sub("\n\n", text).strip()


class DiscogsError(RuntimeError):
    """Raised when a Discogs call that should have data fails at the
    transport layer. Mirrors MusicBrainzError: lets sync_artist tell
    'request failed' apart from 'artist legitimately has no master
    releases' — the latter is a 200 OK with an empty list and must NOT
    raise. sync.py catches this and refuses to stamp synced_at, so the
    artist is retried rather than recorded as fully synced with a
    truncated discography."""

# Per-IP floor: Discogs throttles 60 req/min PER SOURCE IP. One request per
# second per IP.
#
# Measured 2026-08-27 by tools/probe_discogs_ratelimit_key.py, which is the
# probe this comment used to gesture at without naming (it did not exist, so
# the claim was unfalsifiable as written even though it was right):
#   - 6 concurrent lanes sharing ONE token each ran a private 0..11 counter,
#     72 requests in one window, zero 429s  -> the bucket is not the token;
#   - on one pinned IP, authenticated and anonymous requests shared a SINGLE
#     counter, only the advertised cap changed (60 vs 25)  -> the token picks
#     the ceiling, it does not create a bucket;
#   - one IP alone 429s at exactly the 61st request  -> 60 is really enforced.
#
# Consequence worth stating because it has been proposed twice: a SECOND
# Discogs API key buys zero throughput. Only more exit IPs do, linearly.
#
# 1.05, not 1.0: since 2026-10-03 the limiter keeps the floor as the gap
# between call starts (it used to sleep it in front of each call, so a lane
# never got near it). A busy lane now sends exactly one call per floor, and
# 1.0 would sit ON the 60/min ceiling; 1.05 is ~57/min, with the
# remaining-calls header as the backstop.
_DISCOGS_PER_IP_FLOOR = 1.05

# Rate limiter profiles. 'default' = single-IP citizen mode (one lane).
# 'proxy' = one lane per upstream IP (lane_count = PROXY_IP_COUNT), each lane a
# persistent connection throttled at the per-IP floor. Because a lane pins to
# one exit IP behind a connection-bound sticky proxy, per-lane throttling caps
# each IP directly — no division by IP count, and the aggregate is naturally
# (1 / per-IP-floor) * IP count.
_RATE_PROFILE_DEFAULT = dict(
    min_sleep=_DISCOGS_PER_IP_FLOOR, max_sleep=5.0, headroom=10,
)

# Per-lane = per-IP: one lane owns one IP, so it runs at the raw per-IP floor.
_RATE_PROFILE_PER_LANE = dict(
    min_sleep=_DISCOGS_PER_IP_FLOOR, max_sleep=5.0, headroom=10,
)

# Releases per /artists/{id}/releases page. Discogs documents 100 as the
# maximum but serves 500 (measured 2026-10-03), and an uncached page costs
# time in proportion to the artist's WHOLE catalogue, barely to the page
# size: Duke Ellington 16 s for 100 items, 17.3 s for 500. A large artist's
# listing is therefore pages x that cost, and 500 makes it a fifth as many.
_LISTING_PER_PAGE = 500

# Most pages of ONE artist's listing in flight at once, whatever the lane
# count. MEASURED 2026-10-03 through the 13-IP proxy: all 13 lanes on one
# mega-artist made Discogs answer 502 "Discogs is unavailable right now" on
# page after page, through every urllib3 retry, and the listing failed for
# Beethoven, Mozart and Handel alike -- the per-artist query is what Discogs
# runs out of time on, so piling onto one artist overloads it however many
# IPs ask. At 2, 3, 4 and 6 pages at once (Brahms, Tchaikovsky, Chopin,
# Beatles, Elvis, Sinatra) there were no 502s at all. Different artists'
# pages in parallel are fine: prod's 13-lane full sync saw none.
_MAX_PAGE_WORKERS = 3

# Most per-master format lookups (/releases/{main_release}) of ONE artist in
# flight at once. These are cheap, distinct records (~0.35 s each through the
# proxy), unlike the listing pages, so the limit is fairness: one artist's
# first sync must not take every lane from the other workers' listings.
_MAX_DETAIL_WORKERS = 4


class _Prefetch:
    """Fetches keys on worker threads, one Future per key.

    Workers take keys in the order given, so the one the consumer needs next
    is always the first to start. Every request still goes through the
    client's lane pool, which caps what is in flight at the lane count.

    Cancelling sets a plain attribute rather than an Event: it is done from
    a generator's `finally`, which the GC may run on a thread that already
    holds a lock (see _listing_pages). Workers run inside a cancel_scope on
    this object, so once it is set they take no more keys, skip a request
    they have not yet sent and stop retrying the one they are on (see
    sources._lanes.cancel_scope). Only a response already on its way is
    waited out.
    """

    def __init__(self, fetch: Callable[[Hashable], Optional[dict]],
                 keys: Iterable[Hashable], workers: int, name: str):
        self.cancelled = False
        self._futures: dict[Hashable, Future] = {k: Future() for k in keys}
        self._todo: "queue.SimpleQueue[Hashable]" = queue.SimpleQueue()
        for k in self._futures:
            self._todo.put(k)
        for i in range(workers):
            threading.Thread(
                target=self._run, args=(fetch,), daemon=True,
                name=f"discogs-{name}-{i}",
            ).start()

    def _run(self, fetch: Callable[[Hashable], Optional[dict]]) -> None:
        with cancel_scope(self):
            while not self.cancelled:
                try:
                    key = self._todo.get_nowait()
                except queue.Empty:
                    return
                future = self._futures[key]
                future.set_running_or_notify_cancel()
                try:
                    future.set_result(fetch(key))
                except BaseException as exc:
                    future.set_exception(exc)

    def __contains__(self, key: Hashable) -> bool:
        return key in self._futures

    def result(self, key: Hashable) -> Optional[dict]:
        """The key's answer, waiting for it; re-raises what its fetch raised.
        A key outside the prefetched set is the caller's to fetch."""
        return self._futures[key].result()


class _OneByOne:
    """_Prefetch's interface with no threads: each key is fetched when it is
    asked for, on the caller's thread. Used when concurrency is off or would
    be a single worker anyway."""

    def __init__(self, fetch: Callable[[Hashable], Optional[dict]],
                 keys: Iterable[Hashable]):
        self.cancelled = False
        self._fetch = fetch
        self._keys = set(keys)

    def __contains__(self, key: Hashable) -> bool:
        return key in self._keys

    def result(self, key: Hashable) -> Optional[dict]:
        return self._fetch(key)


def _barcode_matches(requested: str, found: Optional[str]) -> bool:
    """Whether two barcode spellings are the same barcode.

    Compared through barcode_variants, so UPC-12 vs EAN-13 padding and the
    spacing real catalogues use ("7 24384 96061 4") do not read as a
    mismatch. A missing barcode never matches: unverifiable is not equal.
    """
    if not found:
        return False
    return bool(set(barcode_variants(requested)) & set(barcode_variants(found)))


def primary_image(data: dict) -> Optional[dict]:
    """The image to show for a Discogs entity: the one flagged primary, else
    the first, else None.

    Module-level because two callers need the same choice — `get_artist_meta`
    for the artist page's hero and `sourcelookup.discogs_artist` for the Add
    page's result thumbnail — and a second copy of this selection is how the
    two come to show different pictures of the same artist.
    """
    images = data.get("images") or []
    return (
        next((i for i in images if i.get("type") == "primary"), None)
        or (images[0] if images else None)
    )


class DiscogsClient(BaseClient):
    def __init__(
        self,
        token: str,
        user_agent: str,
        *,
        proxy_url: Optional[str] = None,
        rate_limit_profile: str = "default",
        proxy_ip_count: int = 1,
        connect_timeout: Optional[float] = None,
        read_timeout: Optional[float] = None,
    ):
        proxied = bool(proxy_url) and rate_limit_profile == "proxy"
        cfg = _RATE_PROFILE_PER_LANE if proxied else _RATE_PROFILE_DEFAULT
        lane_count = max(1, proxy_ip_count) if proxied else 1
        kwargs = {
            "user_agent": user_agent,
            "rate_limiter_factory": lambda: RateLimiter(**cfg),
            "lane_count": lane_count,
            "proxy_url": proxy_url,
            # Applied to every lane's session by BaseClient.
            "default_headers": (
                {"Authorization": f"Discogs token={token}"} if token else None
            ),
            # Discogs's second limiter keys on IP + User-Agent, not on the
            # exit alone: on 2026-10-03 it answered 429 with Retry-After
            # 300+ across the exits at once (a durations run took 26
            # throttles in its first two minutes). One lane's 429 therefore
            # holds every lane, so none keeps sending into the block.
            "park_on_throttle": True,
        }
        if connect_timeout is not None:
            kwargs["connect_timeout"] = connect_timeout
        if read_timeout is not None:
            kwargs["read_timeout"] = read_timeout
        super().__init__(**kwargs)

    def get(self, path: str, params: Optional[dict] = None) -> Optional[dict]:
        url = path if path.startswith("http") else f"{API_BASE}{path}"
        return self.get_json(
            url,
            params=params,
            rate_limit_header="X-Discogs-Ratelimit-Remaining",
        )

    def get_strict(self, path: str,
                   params: Optional[dict] = None) -> Optional[dict]:
        """`get`, but telling "Discogs answered 404" apart from "Discogs did
        not answer".

        Returns the body, **None only for a 404**, and raises
        SourceUnavailable for a 5xx, a transport failure, a non-JSON body or
        a throttle that outlived its retry.

        `get` cannot make that distinction — it maps 404, 500 and a read
        timeout all to None — which is the right contract for a sync loop
        that just skips the record. It is the wrong one anywhere a "not
        found" is read as *evidence*, because an outage then becomes a
        finding. See BaseClient.get_json_strict and SourceUnavailable.
        """
        url = path if path.startswith("http") else f"{API_BASE}{path}"
        return self.get_json_strict(
            url,
            params=params,
            rate_limit_header="X-Discogs-Ratelimit-Remaining",
        )

    # ------------------------------------------------------------------
    # Artist search
    # ------------------------------------------------------------------

    def search_artists(self, query: str, per_page: int = 10) -> list[dict]:
        return self._shape_artist_hits(self.get(
            "/database/search",
            params={"q": query, "type": "artist", "per_page": per_page},
        ))

    def search_artists_strict(self, query: str,
                              per_page: int = 10) -> list[dict]:
        """`search_artists`, but raising SourceUnavailable when Discogs did
        not answer instead of returning an empty list.

        `search_artists` cannot tell "Discogs holds nobody by that name" from
        "Discogs is down": both are []. That is the right contract for the UI
        search box, which shows no results either way, and the wrong one for
        the collection scan, where an empty result is recorded as evidence
        that a folder names nobody and the folder is then reported unresolved
        for the run. See BaseClient.get_json_strict and SourceUnavailable.
        """
        return self._shape_artist_hits(self.get_strict(
            "/database/search",
            params={"q": query, "type": "artist", "per_page": per_page},
        ))

    @staticmethod
    def _shape_artist_hits(data: Optional[dict]) -> list[dict]:
        """Search results as `{discogs_id, name, thumb}`, ranked as returned.

        One shaper for both search entry points: the only difference between
        them is what an unanswered request does, and that must not also become
        two spellings of the result.
        """
        results = []
        for r in (data or {}).get("results", []):
            rid = r.get("id")
            if not rid:
                continue
            results.append({
                "discogs_id": rid,
                "name": r.get("title", ""),
                "thumb": r.get("thumb"),
            })
        return results

    def resolve_artist(self, name: str) -> Optional[int]:
        """Resolve an artist name to a Discogs artist id, or None.

        Used to back-fill a Discogs cross-reference for an artist anchored on
        another source (MusicBrainz/Deezer), so its detail page can link out to
        Discogs and the discography sync can also consult Discogs.

        Matching is deliberately conservative: only a normalize_title-equal hit
        (the same accent/ligature/punctuation folding the rest of the codebase
        uses) is accepted. Unlike Deezer resolution — which anchors the whole
        sync and so falls back to a best-effort top hit — a wrong id here would
        produce a wrong *outbound link*, which is worse than no link, and
        Discogs search is noisy with tribute/various-artist entries. When no
        candidate folds to the same name we return None rather than guess.

        Among same-name candidates the first is taken: the search API returns
        results in relevance order and Discogs carries no catalog-size metric
        (like Deezer's nb_album) to break the tie on.
        """
        try:
            candidates = self.search_artists(name)
        except Exception:
            log.exception("Discogs search_artists failed for %r", name)
            return None

        target = normalize_title(name)
        for c in candidates:
            if normalize_title(c.get("name") or "") == target:
                return c.get("discogs_id")
        return None

    def get_artist_meta(self, artist_id: int) -> Optional[RemoteArtistMeta]:
        """Fetch an artist's images and profile text from /artists/{id}.

        The primary image is preferred (`uri` full-size, `uri150` thumb);
        profiles are cleaned of Discogs bracket markup so the DB stores
        plain text. Returns None on transport failure so callers can tell
        'no data' from 'request failed'."""
        data = self.get(f"/artists/{artist_id}")
        if not data:
            return None

        primary = primary_image(data)

        profile = (data.get("profile") or "").strip()
        return RemoteArtistMeta(
            thumb=(primary or {}).get("uri150"),
            image=(primary or {}).get("uri"),
            bio=clean_profile_markup(profile) or None,
        )

    # ------------------------------------------------------------------
    # Release listing
    # ------------------------------------------------------------------

    def _classify_release(
        self, item: dict, release: Optional[dict] = None,
    ) -> str:
        """
        Best-effort release-type detection for a /artists/{id}/releases item.

        The listing exposes format data in exactly one shape, and it is not
        the one this function originally read:

          - type='release' items carry a flat `format` STRING
            ('7", 45 RPM, Single'), never a `formats` list.
          - type='master' items carry neither. Nor does /masters/{id}. Only
            the release page has `formats`, which is what `release` is: the
            already-fetched /releases/{main_release} payload, or None.

        Reading only `formats` on the listing item therefore matched nothing
        and every Discogs album in the library came out as 'Album' — 557,856
        of them, without a single EP, Single or Compilation.

        Order matters: Single/EP are checked first because they're the most
        format-specific. The richer categories (Live, Remix, …) come next so
        e.g. a 'Live Album' wins as Live rather than Album.

        MusicBrainz still takes precedence on merged records via the
        source-priority override in db.upsert_albums.
        """
        descs: list[str] = []
        names: list[str] = []
        for source in (item, release or {}):
            for fmt in source.get("formats") or []:
                names.append((fmt.get("name") or "").lower())
                descs.extend(d.lower() for d in (fmt.get("descriptions") or []))

        # The flat string is comma-separated and mixes the medium with the
        # descriptors: '7", Promo, Smplr, Single'.
        raw_format = item.get("format")
        if isinstance(raw_format, str):
            descs.extend(part.strip().lower() for part in raw_format.split(","))

        if "single" in descs or "maxi-single" in descs or "single" in names:
            return "Single"
        if "ep" in descs or "ep" in names:
            return "EP"
        # 'Comp' is how the flat `format` string spells Compilation, and it
        # is the second most common descriptor after Promo. Matching is on
        # whole tokens, never substrings — 'ep' would otherwise hit 'Deep'.
        if "compilation" in descs or "comp" in descs:
            return "Compilation"
        if "live" in descs:
            return "Live"
        if "soundtrack" in descs:
            return "Soundtrack"
        if "remix" in descs or "remixes" in descs:
            return "Remix"
        if "mixtape" in descs:
            return "Mixtape"
        if "demo" in descs:
            return "Demo"
        return "Album"

    def list_albums(
        self, artist_id: int, *, classify: bool = True,
        known_types: Optional[Mapping[str, str]] = None,
        concurrent: bool = True,
    ) -> Iterator[tuple[RemoteAlbum, Optional[int]]]:
        """
        Yield (album, master_id) tuples for an artist's releases.

        master_id is returned separately because it's needed later for
        track fetching but isn't part of the canonical RemoteAlbum shape.
        master_id is None for standalone releases (Discogs type="release"):
        these are real releases with no master page, usually older singles.

        `album.source_album_id` is the RELEASE this album maps to — the item's
        own id for a standalone release, and `main_release` for a master.
        Never the master id: the two id spaces overlap and resolve to
        unrelated records (master 21070 is The Cure's 'Killing An Arab';
        release 21070 is a Maas record), so treating one as the other would
        attach another artist's tracklist. It is what /releases/{id} serves,
        which is both the only tracklist a standalone release has and the
        only place a master's format data can be read.

        A master costs one extra request for that format lookup. It is
        skipped when the item carries no main_release, and a failed lookup
        degrades to 'Album' rather than raising — unlike a failed listing
        page, it is not evidence of a truncated discography.

        `classify=False` suppresses that lookup for callers that only want
        titles, so a bounded probe stays bounded — sync._anchor_titles walks
        100 items and would otherwise pay 100 release lookups on the
        artist-add path. Everything else about the yielded album, including
        source_album_id, is unchanged; only release_type falls back to
        'Album'.

        `known_types` maps an already-stored album's normalized title to its
        release_type, and is what stops the lookup being paid on every sync
        forever: a master listed there is yielded with the stored answer and
        costs no request. The stored value is REPLAYED rather than replaced
        by the 'Album' default, because db.upsert_albums lets a Discogs
        record overwrite release_type — yielding the default would clobber a
        correct Single on every sync. Standalone releases are never taken
        from the map: their `format` string types them for free and is more
        current than anything stored.

        `concurrent` (default on) fetches pages 2..N a few at a time once
        the consumer reads past page 1 (see _listing_pages), and a page's
        master lookups a few at a time when the consumer reaches that page.
        Callers that stop early -- the bounded title probes, which islice --
        pass False, so stopping never leaves fetches in flight.

        Raises DiscogsError on HTTP/transport failure (including a failure
        partway through pagination) so a dropped request can't silently
        truncate the discography and let sync_artist stamp synced_at. A
        legitimate 200-OK with no releases yields nothing without raising.
        (Mirrors MusicBrainz.list_albums.)

        **A 404 on the first page also yields nothing without raising**: an
        artist id Discogs does not know is an ANSWER, not an outage. This
        listing therefore goes through `get_strict`, not `get` — the latter
        maps 404, 500 and a read timeout all to None, so the two were
        indistinguishable and both raised. sync._catalogue_titles depends on
        the distinction: it abstains from a stage 2b tie whenever a rival's
        catalogue could not be read, and a rival that provably is not an
        artist was therefore blocking the decision instead of losing it.
        A 404 at page > 1 still raises — page 1 answered, so the artist
        exists and the 404 is a truncated read.
        """
        known = known_types or {}
        for data in self._listing_pages(artist_id, concurrent=concurrent):
            items = [
                item for item in data.get("releases") or []
                if item.get("role") in (None, "Main")
                and item.get("type") in ("master", "release")
            ]
            # One /releases lookup per master this page needs typed: a
            # master carries no format data anywhere but its release page.
            lookups = [
                item["main_release"] for item in items
                if item.get("type") == "master"
                and item.get("main_release")
                and not known.get(album_key(item.get("title", "Unknown")))
            ] if classify else []
            details = self._lookups(
                lookups, lambda rid: self.get(f"/releases/{rid}"),
                limit=_MAX_DETAIL_WORKERS if concurrent else 1,
                name="releases",
            )
            try:
                yield from self._albums_from(items, known, details)
            finally:
                details.cancelled = True

    def _albums_from(
        self, items: list[dict], known: Mapping[str, str], details,
    ) -> Iterator[tuple[RemoteAlbum, Optional[int]]]:
        """list_albums' yield for one page's kept items; `details` serves
        each master's /releases lookup (a _Prefetch or _OneByOne)."""
        for item in items:
            item_type = item.get("type")
            item_id = item.get("id")
            year = item.get("year") or None
            if year is not None and not (1900 <= year <= 2100):
                year = None

            is_master = item_type == "master"
            release_id = item.get("main_release") if is_master else item_id
            title = item.get("title", "Unknown")

            stored = known.get(album_key(title))
            if is_master and stored:
                release_type = stored
            else:
                # Masters carry no format data anywhere but their release
                # page; standalone releases already carry `format`. A
                # master the lookups skipped (classify=False, or no
                # main_release) is typed from the listing alone.
                detail = None
                if is_master and release_id and release_id in details:
                    detail = details.result(release_id)
                release_type = self._classify_release(item, detail)

            yield (
                RemoteAlbum(
                    title=title,
                    year=year,
                    release_type=release_type,
                    thumb=item.get("thumb"),
                    source_album_id=str(release_id) if release_id else None,
                ),
                item_id if is_master else None,
            )

    def _listing_page(self, artist_id: int, page: int) -> Optional[dict]:
        """One /artists/{id}/releases page: the body, or None for a 404.
        Anything else that is not an answer raises DiscogsError."""
        try:
            return self.get_strict(
                f"/artists/{artist_id}/releases",
                params={
                    "sort": "year",
                    "sort_order": "asc",
                    "per_page": _LISTING_PER_PAGE,
                    "page": page,
                },
            )
        except SourceUnavailable as exc:
            raise DiscogsError(
                f"Discogs /artists/{artist_id}/releases request failed "
                f"at page={page}: {exc}"
            ) from exc

    @staticmethod
    def _page_count(artist_id: int, page: int, data: dict) -> Optional[int]:
        """The page count a listing page reports, or None for an empty page
        that reports none.

        The page count is what tells "that was everything" apart from "that
        was page 1 of 9". Treating a missing count as 1 would end pagination
        here: the discography would be truncated to this page, nothing would
        raise, and sync would stamp synced_at on the truncated result. An
        absent or non-numeric count means we cannot know, so fail loudly like
        a dropped request. An empty page has nothing to truncate, so a
        missing count there is not evidence of a lost discography -- it stays
        on the "artist has no releases" path rather than blocking synced_at
        forever on an artist that legitimately has none.
        """
        pagination = data.get("pagination")
        pages = pagination.get("pages") if isinstance(pagination, dict) else None
        if isinstance(pages, int) and not isinstance(pages, bool):
            return pages
        if not (data.get("releases") or []):
            return None
        raise DiscogsError(
            f"Discogs /artists/{artist_id}/releases response at "
            f"page={page} has no usable pagination.pages ({pages!r}) "
            f"-- cannot tell a complete listing from a truncated one"
        )

    def _listing_pages(self, artist_id: int, *,
                       concurrent: bool) -> Iterator[dict]:
        """Every listing page of one artist, in page order.

        Page 1 is fetched alone: it is the only one most artists have, and
        it says how many there are. Once the consumer reads past it, pages
        2..N are fetched on up to _MAX_PAGE_WORKERS threads (fewer with fewer
        lanes; see _Prefetch) and still yielded in order. An uncached page
        costs time in proportion to the artist's WHOLE catalogue (measured 2026-10-03: Duke Ellington
        16 s a page, Zappa 3.5 s), so fetched one after another a mega-artist
        held a single lane for hours -- the last 2h53m of prod's 10h39m full
        sync was Mozart alone -- while the other lanes idled. A few pages
        at once, not all the lanes: see _MAX_PAGE_WORKERS for what more did.

        Each page's own count still decides whether there is a next one,
        exactly as when pages were fetched one by one: a catalogue that
        shrank mid-read ends early (prefetched pages past the end are
        discarded) and one that grew is read on to its new end.
        """
        data = self._listing_page(artist_id, 1)
        if data is None:
            # A 404, and only a 404 -- _listing_page raises for everything
            # else. On page 1 that is Discogs answering: there is no such
            # artist, so the catalogue is empty rather than unread.
            log.info(
                "[discogs] artist %s does not exist (404) — empty "
                "catalogue, not an outage", artist_id,
            )
            return
        pages = self._page_count(artist_id, 1, data)
        yield data
        if pages is None or pages <= 1:
            return

        prefetch = self._lookups(
            range(2, pages + 1), lambda p: self._listing_page(artist_id, p),
            limit=_MAX_PAGE_WORKERS if concurrent else 1, name="pages",
        )
        try:
            page = 2
            while page <= pages:
                data = (prefetch.result(page) if page in prefetch
                        else self._listing_page(artist_id, page))
                if data is None:
                    # Page 1 answered, so the artist DOES exist. A 404 after
                    # that cannot mean "no such artist"; it is a read that
                    # stopped partway, and returning here would yield a
                    # truncated discography as though it were complete.
                    raise DiscogsError(
                        f"Discogs /artists/{artist_id}/releases returned 404 "
                        f"at page={page} after page 1 answered — truncated "
                        f"read, not a missing artist"
                    )
                reported = self._page_count(artist_id, page, data)
                yield data
                if reported is None or page >= reported:
                    return
                pages = reported
                page += 1
        finally:
            # Lock-free on purpose: this runs when the consumer stops early,
            # and for an abandoned generator the GC runs it on whatever
            # thread happens to allocate -- possibly one holding a lock.
            prefetch.cancelled = True

    def _lookups(self, keys, fetch, *, limit: int, name: str):
        """A _Prefetch over `keys` on up to `limit` workers (never more than
        there are lanes), or a _OneByOne when that comes to one worker. A
        single-lane client therefore fetches lazily on the caller's thread,
        exactly as before concurrency existed."""
        keys = list(dict.fromkeys(keys))
        workers = min(len(keys), self.lane_count, limit)
        if workers > 1:
            return _Prefetch(fetch, keys, workers, name)
        return _OneByOne(fetch, keys)

    # ------------------------------------------------------------------
    # Track fetching
    # ------------------------------------------------------------------

    def fetch_tracks(self, master_id: int,
                     strict: bool = False) -> Optional[list[RemoteTrack]]:
        """Tracks from a master's canonical, de-duplicated tracklist.
        `strict`: see _tracks_from."""
        return self._tracks_from(f"/masters/{master_id}", strict)

    def fetch_tracks_for_release(
        self, release_id: int, strict: bool = False,
    ) -> Optional[list[RemoteTrack]]:
        """Tracks from a single release page.

        The fallback for Discogs items of type='release' — standalone
        editions with no master page, which /masters/{id} cannot serve at
        all. Same response shape, so the same parser applies.

        A release page is one physical edition rather than the merged view a
        master gives, so it can carry edition-specific extras (bonus discs,
        regional bonus tracks). That is why the master is still preferred
        wherever one exists; this is what the album has instead of nothing.
        """
        return self._tracks_from(f"/releases/{release_id}", strict)

    def _tracks_from(self, path: str,
                     strict: bool = False) -> Optional[list[RemoteTrack]]:
        """`strict=True` (the duration fill) raises SourceUnavailable when
        Discogs did not answer, instead of returning None as for a 404 -- an
        outage must not be recorded as a verdict."""
        data = (self.get_strict if strict else self.get)(path)
        if not data:
            return None

        tracklist = data.get("tracklist") or []
        if not tracklist:
            return None

        return _parse_tracklist(tracklist) or None

    # ------------------------------------------------------------------
    # Stage 1 — release-first lookup by a global identifier
    #
    # Discogs takes two requests per lookup, unavoidably. Its search results
    # name the artist only as text inside a "Artist - Title" string, and
    # Stage 1's entire output is an artist ID — so the matched release has to
    # be fetched. That is what probe_stage1_endpoints.py did to score
    # agreement, in its own words: "resolve the release to its artist ids
    # (not names)".
    # ------------------------------------------------------------------

    @cached_lookup()
    def get_release(self, release_id: int) -> Optional[dict]:
        """One release, flattened to its ids and global identifiers.

        Returns None when the release names no artist: the artist id is the
        whole point of the lookup, and a release we cannot attribute is not
        an answer. Raises SourceUnavailable when Discogs did not respond.

        `barcode`, `catno` and `label` come back too — they are what the
        pre-insert dedup tier compares when two sources spell one release's
        title differently.
        """
        data = self.get(f"/releases/{int(release_id)}")
        if data is None:
            raise SourceUnavailable(
                f"discogs: release {release_id} did not answer")
        artists = data.get("artists") or []
        artist = artists[0] if artists else {}
        if not data.get("id") or not artist.get("id"):
            return None

        labels = data.get("labels") or []
        label = labels[0] if labels else {}
        barcode = None
        for identifier in data.get("identifiers") or []:
            # The identifiers list mixes barcodes with matrix/runout strings,
            # rights-society codes and mould SIDs. Only one of them is a
            # global identifier.
            if (identifier.get("type") or "").strip().lower() == "barcode":
                barcode = identifier.get("value")
                break

        master_id = data.get("master_id") or None
        return {
            "release_id": int(data["id"]),
            "master_id": int(master_id) if master_id else None,
            "artist_id": int(artist["id"]),
            "artist_name": artist.get("name"),
            "title": data.get("title"),
            "label": label.get("name"),
            "catno": label.get("catno"),
            "barcode": barcode,
        }

    def _search_release_id(self, params: dict) -> Optional[int]:
        """First release id matching a search, or None if nothing matched.

        Discogs answers an unmatched search with 200 and an empty `results`
        list, so a None from get() is unambiguously an outage and raises
        rather than reading as "no such release".
        """
        merged = {"type": "release", "per_page": 5}
        merged.update(params)
        body = self.get("/database/search", params=merged)
        if body is None:
            raise SourceUnavailable("discogs: search did not answer")
        for result in body.get("results") or []:
            if result.get("id"):
                return int(result["id"])
        return None

    @cached_lookup()
    def search_by_barcode(self, barcode: str) -> Optional[dict]:
        """The release carrying this barcode, trying each padding variant.

        **Discogs' `barcode=` parameter does not filter**, which was found by
        running this method against the live API: searching
        `barcode=000000000000` returns three real releases whose own barcodes
        are '0 56775 09082 1', None and '886979846029'. Meanwhile a barcode
        that IS in the catalogue can return zero hits. The parameter is a
        hint, not a constraint.

        So the returned release is verified to actually carry the barcode
        before it is accepted. Without that check this route would attribute
        an artist from a release it never matched — "silence means yes",
        the inversion §5.8 exists to remove. The release is fetched anyway
        for its artist id, so the check costs no extra request.

        A release carrying no barcode is refused: unverifiable is not the
        same as matching.

        Note the catno/label route needs no such guard — those parameters do
        filter, verified live against three nonsense combinations, all of
        which returned zero hits.

        P0.1 measured 63.3% answered for this route with agreement n/a: no
        sample was checkable, so its precision was never measured and this
        hole was invisible.
        """
        for variant in barcode_variants(barcode):
            release_id = self._search_release_id({"barcode": variant})
            if not release_id:
                continue
            found = self.get_release(release_id)
            if found and _barcode_matches(variant, found.get("barcode")):
                return found
        return None

    @cached_lookup()
    def search_by_catno_label(
        self, catno: str, label: str,
    ) -> Optional[dict]:
        """The release matching a catalogue number on a label.

        Discogs exposes `catno` and `label` as real search fields, so this
        narrows at search time rather than after. Measured 90.0% answered at
        n=30 — Discogs' strongest Stage 1 route.

        Both terms are required: a catalogue number alone collides across
        labels ("001" is thousands of releases).
        """
        catno = (catno or "").strip()
        label = (label or "").strip()
        if not catno or not label:
            return None
        release_id = self._search_release_id(
            {"catno": catno, "label": label})
        if not release_id:
            return None
        return self.get_release(release_id)


# ---------------------------------------------------------------------------
# Tracklist parsing
# ---------------------------------------------------------------------------

# A=1, B=1, C=2, D=2, E=3, F=3, ...
def _vinyl_side_to_medium(letter: str) -> int:
    idx = ord(letter.upper()) - ord("A")
    return (idx // 2) + 1


def _parse_position(raw: str, default_medium: int) -> tuple[int, Optional[int]]:
    """
    Parse a Discogs position string into (medium, position_within_medium).

    Examples:
        '1-01' -> (1, 1)
        '2-03' -> (2, 3)
        'A1'   -> (1, 1)   # side A of LP
        'C2'   -> (2, 2)   # side C of double LP
        '5'    -> (default_medium, 5)
        ''     -> (default_medium, None)  # caller assigns sequentially
        'CD2-3' -> (2, 3)  # format-prefixed disc-track
        'DVD4' -> (default_medium, 4)
        'Video' -> (default_medium, None)

    Only a SINGLE letter is a vinyl side. A longer run of letters is a format
    label ('CD', 'DVD', 'BD', 'Video') on a multi-format release: reading its
    first letter as a side put 'CD1-3' and 'CD2-3' both on medium 2, collapsing
    a double CD into one disc, and put 'Video' on medium 11.
    """
    raw = (raw or "").strip()
    if not raw:
        return default_medium, None

    m = _FORMAT_PREFIX_RE.match(raw)
    if m:
        return _parse_position(m.group(1), default_medium)

    if "-" in raw:
        parts = raw.split("-", 1)
        if parts[0].isdigit():
            try:
                return int(parts[0]), int(parts[1])
            except ValueError:
                pass

    if raw[0].isascii() and raw[0].isalpha():
        medium = _vinyl_side_to_medium(raw[0])
        rest = raw[1:].lstrip(".")
        try:
            return medium, int(rest) if rest else None
        except ValueError:
            return medium, None

    try:
        return default_medium, int(raw)
    except ValueError:
        return default_medium, None


# Two or more leading letters: a format label, never a vinyl side. Group 1 is
# what follows it, separators trimmed; empty for a bare label like 'Video'.
_FORMAT_PREFIX_RE = re.compile(r"^[A-Za-z]{2,}[\s.\-]*(.*)$")


# Depth bound for the sub_tracks walk below. Real Discogs data nests one
# level (occasionally two, for staged works); the bound exists only so
# malformed remote data can't drive unbounded recursion.
_MAX_SUBTRACK_DEPTH = 4


def _iter_track_entries(
    entries: Optional[list[dict]], depth: int = 0,
) -> Iterator[dict]:
    """Yield the playable ('track') entries of a Discogs tracklist.

    Work-structured releases — classical above all — put nothing playable
    at the top level: it is headings and 'index' entries, and every real
    track hangs off an index's `sub_tracks`. Skipping non-track entries
    without descending returns zero tracks for such a release, which
    fetch_tracks cannot tell apart from "no tracklist", so the album is
    never stamped tracks_synced_at and its artist reports
    incomplete_tracks on every sync forever.

    A 'track' entry is yielded and NOT descended into: when one carries
    sub_tracks they are a movement break-down of that same track, so
    taking both would count the music twice.
    """
    for entry in entries or []:
        if entry.get("type_") == "track":
            yield entry
        elif depth < _MAX_SUBTRACK_DEPTH:
            yield from _iter_track_entries(entry.get("sub_tracks"), depth + 1)


def _duration_seconds(value) -> Optional[int]:
    """Discogs writes a duration as text — "4:32", "1:02:33", or "".

    Unlike Deezer's integer seconds this needs parsing, and the hour form is
    not optional: a DJ mix or a live set read as m:ss becomes 62 seconds and
    agrees with nothing.

    Returns None for absent or unparsable text — never 0. Discogs genuinely
    holds no duration for a great many tracks, and a zero would be a
    duration that compares equal to every other missing one.

    Seconds past 59 ("0:75") are accepted rather than rejected: real Discogs
    data carries them, they are unambiguous, and refusing them loses a
    comparable track for nothing.
    """
    text = str(value or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) not in (2, 3) or not all(p.strip().isdigit() for p in parts):
        return None
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total or None


def _parse_tracklist(tracklist: list[dict]) -> list[RemoteTrack]:
    """
    Parse a Discogs tracklist into normalized RemoteTrack entries.

    Tracks nested under 'index' entries are pulled up and parsed in place
    — see _iter_track_entries. Their positions ('1-1', '2-3') carry the
    disc, so a nested release still resolves its media correctly.

    Medium is derived from track positions ('2-03' -> medium 2, 'C1' ->
    medium 2). Headings are NOT used to bump the medium counter: on
    Discogs masters, headings are overwhelmingly section labels ('Bonus
    Tracks', suite names) rather than disc breaks, and bumping on every
    heading mis-splits single-disc albums into multi-disc ones. Genuine
    multi-disc releases encode the disc in the position string, which
    _parse_position already handles. Tracks with no medium hint default
    to medium 1.

    Tracks without a parsable position are numbered sequentially within
    their inferred medium; remaining per-medium collisions fall back to
    full sequential renumbering. (db.save_tracks also renumbers as a
    final safety net, but doing it here keeps the source data clean.)
    """
    tracks: list[RemoteTrack] = []

    for entry in _iter_track_entries(tracklist):
        medium, pos = _parse_position(entry.get("position", ""), 1)
        tracks.append(RemoteTrack(
            medium_number=medium,
            position=pos if pos is not None else 0,
            # `or`, not a .get default: a null title arrives as a present key,
            # and tracks.title is NOT NULL, so None would fail the album's
            # save_tracks on every sync.
            title=entry.get("title") or "Unknown",
            duration_s=_duration_seconds(entry.get("duration")),
        ))

    # Renumber positions sequentially within each medium where missing/zero,
    # and ensure all positions are unique per medium (some Discogs data has
    # duplicate positions for hidden tracks etc).
    per_medium: dict[int, int] = {}
    for track in tracks:
        per_medium[track.medium_number] = per_medium.get(track.medium_number, 0) + 1
        if track.position <= 0:
            track.position = per_medium[track.medium_number]

    # Resolve duplicates: if positions collide within a medium, fall back to
    # sequential numbering for that medium.
    by_medium: dict[int, list[RemoteTrack]] = {}
    for t in tracks:
        by_medium.setdefault(t.medium_number, []).append(t)

    for medium, items in by_medium.items():
        positions = [t.position for t in items]
        if len(positions) != len(set(positions)):
            for i, t in enumerate(items, start=1):
                t.position = i

    return tracks
