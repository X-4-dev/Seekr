"""
Deezer source client.

Deezer's published limit is ~50 req/5sec, so a 0.2s min_sleep is generous.
The list_albums() pass also returns a normalized-title -> deezer_album_id
catalog so callers can avoid re-paginating during track fetches.

Two routes, and the difference is WHOSE IP the limit belongs to:

  * proxied (RATE_LIMIT_PROFILE=proxy) -- one lane per rotator exit IP, each
    floored at the per-IP rate, because a lane owns its IP.
  * direct (DEEZER_DIRECT, the default) -- a small pool on this host's single
    IP, its floor multiplied by the lane count so the POOL stays inside the
    per-IP budget. 50 req/5s is more than one machine needs, and a rotator
    exit IP arrives at Deezer's edge already hot: an opaque 403 HTML page,
    not a 429, on a request the same URL answers fine from the host.
"""

from __future__ import annotations

import logging
from typing import Iterator, Optional

from matching import album_key, normalize_title

from .lookupcache import cached_lookup

from . import (
    BaseClient,
    RateLimiter,
    RemoteAlbum,
    RemoteArtistMeta,
    RemoteTopTrack,
    RemoteTrack,
    SourceUnavailable,
)

log = logging.getLogger(__name__)

API_BASE = "https://api.deezer.com"
SOURCE_NAME = "deezer"

_TYPE_MAP = {
    "album":   "Album",
    "ep":      "EP",
    "single":  "Single",
    "compile": "Compilation",
}


class DeezerError(RuntimeError):
    """Raised when a Deezer call that should have data fails. Mirrors
    DiscogsError / MusicBrainzError: lets sync_artist tell 'request failed'
    apart from 'artist legitimately has no albums' — the latter is a 200 OK
    with an empty list and must NOT raise. sync.py catches this and refuses
    to stamp synced_at, so the artist is retried rather than recorded as
    fully synced with a truncated (or empty) discography."""


# Deezer signals API errors with HTTP 200 + {"error": {...}}. This code means
# "no such item" (DataException) — for an album listing that's an empty
# discography, not a transport fault, so it must not raise.
_DEEZER_DATA_NOT_FOUND = 800

# Deezer fronts the API with an edge/WAF that answers an IP-reputation or
# burst block with `403 Access Denied` + an HTML body — NOT 429, and not the
# 200-OK error envelope the application itself uses (see the note above:
# every app-level fault, including quota, arrives as 200 + {"error": ...}).
# So a 403 from api.deezer.com is never an authorization failure we could fix
# by changing the request; it means "this exit IP is blocked right now", which
# is transient and worth retrying after a backoff.
#
# This matters most mid-pagination. A block on page 2+ used to abort the whole
# discography via DeezerError, and only artists with >100 releases paginate at
# all — so the artists who lost their catalogs were the prolific ones, and the
# failure looked like it correlated with whatever those artists had in common.
_DEEZER_THROTTLE_STATUSES = (429, 403)

# Per-IP floor: Deezer documents ~50 req/5sec = 10 req/sec PER IP. Probe
# results suggest the real ceiling is higher but we stay close to docs to
# avoid surprises. 0.12s per-IP is ~8.3/sec/IP: since 2026-10-03 the limiter
# keeps the floor as the gap between call starts, so a busy lane sends
# exactly one call per floor, and 0.1 would sit ON the ceiling that Deezer's
# edge enforces with an opaque 403.
_DEEZER_PER_IP_FLOOR = 0.12

# DIRECT mode's per-IP spacing: 0.125s = 8 req/sec, a fifth under the
# published ceiling. More margin than the proxied floor, because every
# lane leaves by the one local IP, and the same address also serves the
# artwork cache's own fetches.
_DEEZER_DIRECT_IP_FLOOR = 0.125

# Lanes in direct mode. Concurrency still buys throughput once the budget is
# fixed: a single lane would idle the IP for its whole round-trip (~3 req/sec
# at a 200ms latency), while four lanes reach the 8 req/sec the floor allows.
# Not tied to PROXY_IP_COUNT -- that counts exit IPs, and direct mode has one.
_DEEZER_DIRECT_LANES = 4

# Rate limiter profiles. 'default' = single-IP citizen mode (one lane, a
# conservative 0.2s). 'proxy' = one lane per upstream IP (lane_count =
# PROXY_IP_COUNT), each lane a persistent connection throttled at the per-IP
# floor (0.1s). A lane pins to one exit IP behind a connection-bound sticky
# proxy, so there is no division by IP count.
_RATE_PROFILE_DEFAULT = dict(min_sleep=0.2, max_sleep=1.0, headroom=0)
_RATE_PROFILE_PER_LANE = dict(min_sleep=_DEEZER_PER_IP_FLOOR, max_sleep=1.0, headroom=0)


def _direct_profile(lanes: int) -> dict:
    """The direct-mode limiter config for `lanes` lanes on ONE exit IP.

    The lane count is multiplied INTO the floor, and that is the whole of
    direct mode's correctness: every other profile here is per-lane because a
    lane owns an exit IP, so the per-lane floor and the per-IP budget are the
    same number. Direct, the lanes share an address -- N lanes at the per-IP
    floor would spend N times the ceiling, and the symptom would be the exact
    403 this route exists to escape.
    """
    return dict(min_sleep=_DEEZER_DIRECT_IP_FLOOR * max(1, lanes),
                max_sleep=1.0, headroom=0)


def _normalize_track(raw: Optional[dict]) -> Optional[dict]:
    """Flatten one Deezer track object into the shape identification uses.

    Returns None for a row carrying no id or no artist. The bridge's entire
    output is an artist, so a track that cannot name one is not a candidate —
    and one malformed row in a search page must not lose the good ones.
    """
    if not raw or not raw.get("id"):
        return None
    artist = raw.get("artist") or {}
    if not artist.get("id"):
        return None
    album = raw.get("album") or {}
    return {
        "track_id": int(raw["id"]),
        "isrc": raw.get("isrc"),
        "title": raw.get("title"),
        "duration": int(raw.get("duration") or 0),
        "artist_id": int(artist["id"]),
        "artist_name": artist.get("name"),
        "album_id": int(album["id"]) if album.get("id") else None,
    }


def _duration_seconds(value) -> Optional[int]:
    """Deezer's per-track `duration`, in whole seconds.

    Already an integer count in the payload, so this only guards the shape.
    Returns None for anything unusable — never 0, which is a duration and
    would compare equal to every other unusable track.
    """
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def _count(value) -> int:
    """One API-supplied count, coerced to an int it is safe to sort and
    format with. Anything unusable is 0.

    `value or 0` looks safe and is not: a non-integer is truthy, so it
    survives the `or` and then raises `TypeError: '<' not supported between
    'str' and 'int'` inside a sort — taking the whole source out with it,
    silently, because every caller of these methods logs and swallows.
    MusicBrainz has already done exactly this with `score` (see
    `musicbrainz._search_score`, which exists for that reason), so it is a
    shape this codebase has been bitten by rather than a hypothetical.

    `bool` is excluded rather than coerced: `True` is an `int` and would
    render as "1 album".
    """
    if isinstance(value, bool):
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _catalog_size(r: dict) -> tuple[int, int]:
    """Deezer's catalogue size for one hit, coerced, biggest first.

    One definition, because `resolve_artist` and `search_artists` both rank
    by it and they must rank identically.
    """
    return (_count(r.get("nb_album")), _count(r.get("nb_fan")))


def album_count_parts(doc: dict) -> list[str]:
    """Deezer's catalogue size as a one-item subtitle, or nothing.

    Deezer's namesakes are overwhelmingly thin karaoke and tribute pages, and
    `nb_album` is the field that exposes them — it is already read to sort
    search results, so this is free. Zero and missing both say nothing: "0
    albums" beneath a name reads as a failed fetch rather than as evidence,
    and the row's position at the bottom of the sort already carries it.

    Coerced through the same `_count` the sort uses, so a stringified count
    cannot rank a row first and then leave it with no subtitle to say why.
    """
    count = _count(doc.get("nb_album"))
    if count <= 0:
        return []
    return [f"{count:,} album" + ("" if count == 1 else "s")]


class DeezerClient(BaseClient):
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
        direct: bool = False,
        direct_lanes: Optional[int] = None,
    ):
        proxied = bool(proxy_url) and rate_limit_profile == "proxy"

        # `direct` only means something to a client that WOULD have been
        # proxied. An install with no proxy already leaves by the local IP at
        # the citizen floor, and turning a documented default on must not
        # retune the installs that never had the problem this route solves.
        #: Public because the floor that applies depends on it, and the two
        #: are not interchangeable: proxied it is per-lane, direct it is the
        #: whole IP's budget. Mirrors MusicBrainzClient.local.
        self.direct = direct = proxied and direct
        if direct:
            # A tailnet-free version of the mirror's reasoning: we are no
            # longer asking the rotator, so the lane-per-IP model does not
            # apply. One IP, a small pool on it, and a floor that knows how
            # many lanes are sharing the budget.
            proxy_url = None
            lane_count = max(1, direct_lanes or _DEEZER_DIRECT_LANES)
            cfg = _direct_profile(lane_count)
        else:
            cfg = _RATE_PROFILE_PER_LANE if proxied else _RATE_PROFILE_DEFAULT
            lane_count = max(1, proxy_ip_count) if proxied else 1
        #: Scales a configured per-IP floor onto the lanes sharing that IP
        #: (see set_rate_floor). 1 when not direct, so the scaling is a
        #: no-op on every other path.
        self._floor_lane_multiplier = lane_count if direct else 1
        kwargs = {
            "user_agent": user_agent,
            "rate_limiter_factory": lambda: RateLimiter(**cfg),
            "lane_count": lane_count,
            "proxy_url": proxy_url,
            "throttle_statuses": _DEEZER_THROTTLE_STATUSES,
        }
        if connect_timeout is not None:
            kwargs["connect_timeout"] = connect_timeout
        if read_timeout is not None:
            kwargs["read_timeout"] = read_timeout
        super().__init__(**kwargs)
        self._token = token

    def set_rate_floor(self, seconds: Optional[float]) -> None:
        """Re-floor the lanes, reading `seconds` as a PER-IP rate.

        The base class applies a floor per lane, which is the same thing as
        per-IP everywhere except here: in direct mode the lanes share one
        address, so a configured 0.1 means "10 requests a second from this
        machine", not "10 from each of four lanes". Scaling it by the lane
        count is what makes RATE_FLOOR_DEEZER_DIRECT mean Deezer's published
        ceiling -- the only number an operator has to go on.

        Outside direct mode the multiplier is 1 and this is the base class's
        behaviour unchanged. None still reverts to the compiled default,
        which was already scaled at construction.
        """
        if seconds is not None:
            seconds = seconds * self._floor_lane_multiplier
        super().set_rate_floor(seconds)

    def get(self, url: str, params: Optional[dict] = None) -> Optional[dict]:
        merged = {}
        if self._token:
            merged["access_token"] = self._token
        if params:
            merged.update(params)
        full = url if url.startswith("http") else f"{API_BASE}{url}"
        return self.get_json(full, params=merged)

    def get_strict(self, url: str,
                   params: Optional[dict] = None) -> Optional[dict]:
        """`get`, but telling "Deezer holds no such item" apart from "Deezer
        did not answer".

        Returns the body, **None only for Deezer's code-800 DataException**,
        and raises SourceUnavailable for a transport failure, a non-JSON body,
        a throttle that outlived its retry, or any other error envelope
        (quota exhaustion being the common one).

        Deezer needs this more than the other two clients, not less: it
        reports every application-level fault as HTTP 200 with an `error`
        envelope, so `get` hands an outage back looking like data. The
        discrimination itself is `_answered`, which the identification path
        already relies on; this is the same test on the generic route, for
        callers that read a not-found as evidence. See MusicBrainzClient.
        get_strict and DiscogsClient.get_strict.
        """
        return self._answered(self.get(url, params=params), f"GET {url}")

    # ------------------------------------------------------------------
    # Artist resolution
    # ------------------------------------------------------------------

    def resolve_artist(self, name: str) -> Optional[int]:
        """Resolve an artist name to a Deezer artist id.

        Matching uses normalize_title (the same accent/ligature/punctuation
        folding the rest of the codebase uses) rather than a raw .lower()
        compare, so curly vs straight quotes, en-dash vs hyphen, and accent
        differences between our tags and Deezer's catalog still match
        (e.g. "Rag'n'Bone Man", "Bachman–Turner Overdrive", "Aoife O'Donovan").

        Among same-name candidates, prefer the one with the largest catalog:
        Deezer often carries a populated canonical artist plus thin duplicate
        / tribute / karaoke pages under an identical display name (e.g. a
        real "Cat Stevens" alongside an empty one). The old code returned
        whichever appeared first, which silently anchored artists to a page
        with no discography — they then synced zero albums and never got a
        deezer_album_id on any row.
        """
        data = self.get(
            "/search/artist",
            params={"q": name, "limit": 10},
        ) or {}

        results = data.get("data") or []
        if not results:
            return None

        target = normalize_title(name)
        exact = [
            r for r in results
            if normalize_title(r.get("name") or "") == target
        ]
        if exact:
            return max(exact, key=_catalog_size).get("id")

        # No normalized name match — accents/punctuation Deezer spells
        # differently, or a non-Latin name vs a romanized catalog entry
        # ("かめりあ" -> "Camellia"). The top hit is a guess either way, so
        # bias it toward a result with a real discography rather than an
        # empty topic page, and log it so these picks are auditable instead
        # of silently wrong.
        best = max(results, key=_catalog_size)
        log.warning(
            "Deezer resolve_artist: no normalized name match for %r; "
            "best-effort pick %r (id=%s, nb_album=%s)",
            name, best.get("name"), best.get("id"), best.get("nb_album"),
        )
        return best.get("id")

    def search_artists(self, query: str, limit: int = 10) -> list[dict]:
        """Search for artists by name and return up to `limit` candidates.

        Results are sorted by nb_album descending — same catalog-size bias as
        resolve_artist — so the canonical artist page ranks above thin tribute
        or karaoke duplicates that share the same display name.
        """
        data = self.get(
            "/search/artist",
            params={"q": query, "limit": limit},
        ) or {}

        results = data.get("data") or []

        return [
            {
                "source": "deezer",
                "source_artist_id": str(r["id"]),
                "name": r.get("name", ""),
                "thumb": r.get("picture_small"),
                "detail_parts": album_count_parts(r),
            }
            for r in sorted(results, key=_catalog_size, reverse=True)
            if r.get("id")
        ]

    def get_artist_meta(self, deezer_artist_id: int) -> Optional[RemoteArtistMeta]:
        """Fetch an artist's picture URLs. Deezer is the best free artist-
        image source (Last.fm dropped real images from its API), but carries
        no biography — `bio` is always None here. Returns None on transport
        failure so callers can tell 'no data' from 'request failed'."""
        data = self.get(f"/artist/{deezer_artist_id}")
        if not data:
            return None
        return RemoteArtistMeta(
            thumb=data.get("picture_medium") or data.get("picture"),
            image=data.get("picture_xl") or data.get("picture_big"),
        )

    # ------------------------------------------------------------------
    # Album listing (with catalog capture)
    # ------------------------------------------------------------------

    def list_albums(
        self,
        deezer_artist_id: int,
    ) -> Iterator[RemoteAlbum]:
        """
        Yield albums for a Deezer artist.

        Sync callers may also want the title->id catalog produced as a side
        effect for later track fetching; use list_albums_with_catalog() for
        that case to avoid a second pagination pass.
        """
        for album, _ in self.list_albums_with_catalog(deezer_artist_id):
            yield album

    def list_albums_with_catalog(
        self,
        deezer_artist_id: int,
    ) -> Iterator[tuple[RemoteAlbum, int]]:
        """Yield (album, deezer_album_id) pairs.

        Raises DeezerError on HTTP/transport failure (including a failure
        partway through pagination) and on Deezer's 200-OK error envelope
        (e.g. quota exceeded), so a dropped request can't silently truncate
        the discography and let sync_artist stamp synced_at. A "no data"
        envelope (code 800 — unknown artist) and a legitimate 200-OK with no
        albums both yield nothing without raising. (Mirrors
        Discogs/MusicBrainz.list_albums.)
        """
        url = f"/artist/{deezer_artist_id}/albums"
        params: dict = {"limit": 100}

        while url:
            data = self.get(url, params=params)
            if data is None:
                raise DeezerError(
                    f"Deezer /artist/{deezer_artist_id}/albums request "
                    f"failed at {url}"
                )
            err = data.get("error")
            if isinstance(err, dict):
                if err.get("code") == _DEEZER_DATA_NOT_FOUND:
                    return
                raise DeezerError(
                    f"Deezer /artist/{deezer_artist_id}/albums returned an "
                    f"error: {err.get('message') or err}"
                )

            for item in data.get("data") or []:
                rtype = _TYPE_MAP.get(
                    (item.get("record_type") or "").lower(),
                    "Other",
                )

                raw_date = item.get("release_date") or ""
                year = int(raw_date[:4]) if raw_date[:4].isdigit() else None
                if year is not None and not (1900 <= year <= 2100):
                    year = None

                album_id = item.get("id")
                yield (
                    RemoteAlbum(
                        title=item.get("title", "Unknown"),
                        year=year,
                        release_type=rtype,
                        thumb=item.get("cover_medium") or item.get("cover"),
                        source_album_id=str(album_id) if album_id else None,
                    ),
                    album_id,
                )

            url = data.get("next")
            params = {}

    def build_catalog(self, deezer_artist_id: int) -> dict[str, int]:
        """Return a normalized_title -> deezer_album_id mapping."""
        catalog: dict[str, int] = {}
        for album, deezer_album_id in self.list_albums_with_catalog(deezer_artist_id):
            if deezer_album_id:
                catalog[album_key(album.title)] = deezer_album_id
        return catalog

    # ------------------------------------------------------------------
    # Track fetching
    # ------------------------------------------------------------------

    def fetch_tracks(self, deezer_album_id: int,
                     strict: bool = False) -> Optional[list[RemoteTrack]]:
        """Fetch an album's full tracklist, following the `next` cursor.

        Deezer pages this endpoint like the album list, so a long album
        (box set, big compilation) spans multiple pages. A failure on any
        page returns None rather than a partial list — a truncated result
        would be saved and stamped tracks_synced_at, never to be retried.
        That covers both ways Deezer reports a fault: a transport failure
        (get returns None) and the 200-OK error envelope it uses for
        app-level errors such as quota exhaustion. The envelope carries no
        "data" and no "next", so without an explicit check it would end
        pagination quietly and pass off the pages fetched so far as the
        whole tracklist. Unlike list_albums_with_catalog there is no code-800
        special case: for a tracklist "unknown album" and "request failed"
        are both just "no tracks", which is what None already means.

        `strict=True` (the duration fill) goes through get_strict: an error
        envelope other than code 800, or no answer at all, raises
        SourceUnavailable instead -- an outage must not be recorded as a
        verdict. Code 800 still reads as "no tracks" and takes the inline
        fallback, strictly too.
        """
        get = self.get_strict if strict else self.get
        url: Optional[str] = f"/album/{deezer_album_id}/tracks"
        params: Optional[dict] = {"limit": 200}
        tracks: list[RemoteTrack] = []

        first_page = True
        while url:
            data = get(url, params=params)
            if not data:
                # A failure on page 1 has collected nothing, so the album
                # payload's capped tracklist cannot truncate anything. Later
                # pages already hold a partial list — see the fallback's own
                # docstring for why it must not be used there.
                return self._inline_tracks(deezer_album_id, strict) if first_page else None
            err = data.get("error")
            if isinstance(err, dict):
                log.warning(
                    "Deezer /album/%s/tracks returned an error: %s",
                    deezer_album_id, err.get("message") or err,
                )
                return self._inline_tracks(deezer_album_id, strict) if first_page else None
            first_page = False
            for item in data.get("data") or []:
                tracks.append(RemoteTrack(
                    medium_number=int(item.get("disk_number") or 1),
                    position=int(item.get("track_position") or 0),
                    title=item.get("title", "Unknown"),
                    duration_s=_duration_seconds(item.get("duration")),
                ))
            url = data.get("next")
            params = None

        # A well-formed but empty page is the other way Deezer withholds a
        # tracklist it will still serve inline.
        return tracks if tracks else self._inline_tracks(deezer_album_id, strict)

    def _inline_tracks(
        self, deezer_album_id: int, strict: bool = False,
    ) -> Optional[list[RemoteTrack]]:
        """Tracks from the album payload, when /album/{id}/tracks gave none.

        Deezer answers the tracks endpoint with a DataException for albums
        whose tracklist it nonetheless hands over inline on /album/{id}
        (album 10543632, 'Touched', 5 tracks). Without this those albums
        never got tracks, so `tracks_synced_at` stayed NULL and their artist
        could never stamp `synced_at`.

        Only used when nothing has been collected yet. The inline list is
        capped by Deezer and carries no `next`, so applying it after a
        mid-pagination failure would swap a known-partial list for a
        differently-partial one and stamp it as complete.

        The inline items carry no disk_number or track_position, so tracks
        are numbered sequentially on one medium. `db.save_tracks` renumbers
        anyway; doing it here keeps the source data honest.
        """
        album = (self.get_strict if strict else self.get)(f"/album/{deezer_album_id}")
        if not album:
            return None
        err = album.get("error")
        if isinstance(err, dict):
            log.warning(
                "Deezer /album/%s returned an error: %s",
                deezer_album_id, err.get("message") or err,
            )
            return None

        items = (album.get("tracks") or {}).get("data") or []
        tracks = [
            RemoteTrack(
                medium_number=int(item.get("disk_number") or 1),
                position=int(item.get("track_position") or 0) or i,
                title=item.get("title", "Unknown"),
                duration_s=_duration_seconds(item.get("duration")),
            )
            for i, item in enumerate(items, start=1)
        ]
        return tracks or None

    def top_tracks(
        self, deezer_artist_id: int, limit: int = 10,
    ) -> list[RemoteTopTrack]:
        """Return an artist's most-streamed tracks via /artist/{id}/top,
        most popular first, following the `next` cursor like fetch_tracks.

        This is the popularity fallback behind Last.fm, best-effort by
        design: it never raises. An error envelope (code 800 = unknown
        artist, a normal miss), a transport failure, or a failure partway
        through pagination all degrade to whatever was collected so far
        (possibly ``[]``) — the caller treats an empty result as "no
        popularity data", never as an aborted import. (Contrast
        list_albums_with_catalog, where a partial listing must raise.)
        """
        url: Optional[str] = f"/artist/{deezer_artist_id}/top"
        params: Optional[dict] = {"limit": min(limit, 100)}
        out: list[RemoteTopTrack] = []

        while url and len(out) < limit:
            data = self.get(url, params=params)
            if not data:
                break
            err = data.get("error")
            if isinstance(err, dict):
                if err.get("code") == _DEEZER_DATA_NOT_FOUND:
                    log.debug(
                        "Deezer artist %s unknown (no top tracks)",
                        deezer_artist_id,
                    )
                else:
                    log.warning(
                        "Deezer /artist/%s/top returned an error: %s",
                        deezer_artist_id, err.get("message") or err,
                    )
                break
            for item in data.get("data") or []:
                title = (item.get("title") or "").strip()
                if not title:
                    continue
                out.append(RemoteTopTrack(title=title, rank=len(out) + 1))
            url = data.get("next")
            params = None

        return out[:limit]

    # ------------------------------------------------------------------
    # Stage 1 / the track bridge — identifier-first lookups
    # ------------------------------------------------------------------

    def _answered(self, data: Optional[dict], what: str) -> Optional[dict]:
        """Separate "no such item" from "Deezer did not answer".

        Deezer reports every application-level fault as HTTP 200 with an
        `error` envelope, so `get` hands them back looking like data. Code
        800 (DataException) genuinely means the item does not exist — an
        answer. Every other code is a fault, quota exhaustion being the
        common one, and must NOT be read as "this identifier is unknown":
        identification records a refusal and may drop the artist, so an
        outage mistaken for evidence deletes something real.

        Returns None for a clean not-found, the body when it is usable, and
        raises otherwise.
        """
        if data is None:
            raise SourceUnavailable(f"deezer: {what} did not answer")
        if not isinstance(data, dict):
            # Deezer answers every real request with an object, so anything
            # else is a malformed answer, not a clean not-found. Reading it
            # with .get() raised AttributeError instead — which is neither
            # SourceUnavailable nor None, so it escaped every caller's
            # handling and 500'd the route. This runs INSIDE get_strict, so
            # sourcelookup's own guard on the returned body is downstream of
            # it and never got the chance.
            raise SourceUnavailable(
                f"deezer: {what} returned {type(data).__name__}, not an object")
        err = data.get("error")
        if isinstance(err, dict):
            if err.get("code") == _DEEZER_DATA_NOT_FOUND:
                return None
            raise SourceUnavailable(
                f"deezer: {what} returned an error: "
                f"{err.get('message') or err}"
            )
        return data

    @cached_lookup()
    def track_by_isrc(self, isrc: str) -> Optional[dict]:
        """The Deezer track carrying this ISRC, or None if it holds none.

        Deezer's only Stage 1 key: P0.1 dropped `/album/upc:` at 46.7%,
        while this route answered 100% of 30 real keys.
        """
        key = (isrc or "").strip().upper().replace("-", "")
        if not key:
            return None
        body = self._answered(
            self.get(f"/track/isrc:{key}"), f"ISRC lookup {key}")
        return _normalize_track(body)

    @cached_lookup()
    def get_track(self, track_id: int) -> Optional[dict]:
        """One track by id — the second half of the bridge, which searches by
        title and duration and then reads the ISRC off the matched track."""
        body = self._answered(
            self.get(f"/track/{int(track_id)}"), f"track {track_id}")
        return _normalize_track(body)

    @cached_lookup()
    def search_track(
        self, title: str, artist: str, limit: int = 10, *,
        fielded: bool = True,
    ) -> list[dict]:
        """Candidate tracks for a title + artist credit, most relevant first.

        Deliberately returns *candidates*, not a decision. The caller accepts
        one only if its duration is within tolerance, which is what keeps the
        bridge a countable threshold rather than a name judgement — and the
        measured precision of that gate is ~100% (106/106 on ground truth).

        Quotes in either term are neutralized: an unescaped quote breaks the
        fielded query and Deezer answers with unrelated results rather than
        an error, which is a wrong answer instead of a visible failure.
        """
        title = (title or "").strip()
        artist = (artist or "").strip()
        if not title or not artist:
            return []
        safe_title = title.replace('"', " ").strip()
        safe_artist = artist.replace('"', " ").strip()
        # `fielded` picks the query shape, and BOTH are needed. Deezer's
        # fielded syntax is exact and brittle: measured live,
        # artist:"Radiohead" track:"Creep" answers 3 while
        # artist:"Daft Punk" track:"One More Time" answers ZERO -- for a
        # track Deezer plainly has, which the unfielded form returns first
        # with the right duration. Fielded is the precise shape and is tried
        # first; the caller falls back to unfielded rather than concluding
        # the track does not exist.
        if fielded:
            query = f'artist:"{safe_artist}" track:"{safe_title}"'
        else:
            query = f"{safe_artist} {safe_title}"
        body = self._answered(
            self.get(
                "/search/track",
                params={"q": query, "limit": limit},
            ),
            "track search",
        )
        if not body:
            return []
        out = []
        for raw in body.get("data") or []:
            normalized = _normalize_track(raw)
            if normalized:
                out.append(normalized)
        return out
