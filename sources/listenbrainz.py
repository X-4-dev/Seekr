"""
ListenBrainz source client — artist *discovery* and *popularity*.

Like Last.fm and the Spotify scraper, ListenBrainz (LB) is not a content
source: it never supplies the authoritative album/track discography and is not
part of the sync priority chain. It answers discovery questions that feed the
normal artist-add flow, all keyed on MusicBrainz ids (LB is MBID-native, so no
name-resolution guesswork):

  - "what are this artist's most-streamed recordings?" (popularity API) — a
    complementary provider for the `want:"popular"` scope, tried after Last.fm.
  - "who is similar to this artist?" (Labs similar-artists dataset).
  - "who are the most-scrobbled artists sitewide?" (statistics API).
  - "what has just been released?" (explore/fresh-releases).
  - "what genre tags does this release-group carry?" (metadata API).

LB spans two hosts, both reachable through the same client:
  - api.listenbrainz.org   — statistics, popularity, metadata.
  - labs.api.listenbrainz.org — the similar-artists dataset hoster.

Most endpoints are keyless. The popularity API is not: since 2026-08-27 it
answers 401 ("you need to provide an Auth token for this endpoint") for all
but a few cached artists. A user token (free, listenbrainz.org/settings/)
opens it; pass it as `token` (LISTENBRAINZ_TOKEN). Only the popularity call
carries it — the keyless endpoints keep their own per-IP budgets.

Every method is null-tolerant and never raises: discovery/popularity data is
not sync-integrity data, so a transport failure, an error payload, or LB's
periodic "Popularity API disabled under load" 500 all degrade to an empty
result and let the caller fall through to the next source.
"""

from __future__ import annotations

import logging
from typing import Optional

from . import BaseClient, RateLimiter, RemoteTopTrack

log = logging.getLogger(__name__)

API_BASE = "https://api.listenbrainz.org"
LABS_BASE = "https://labs.api.listenbrainz.org"
SOURCE_NAME = "listenbrainz"

# LB publishes an artist-similarity graph under several tuning "algorithms";
# this is the general-purpose session-based one the web UI uses by default.
DEFAULT_SIMILAR_ALGORITHM = (
    "session_based_days_7500_session_300_contribution_5_"
    "threshold_10_limit_100_filter_True_skip_30"
)

# How deep the sitewide statistics *ranking itself* goes — not a page size.
# The distinction matters: a page size can be paged past, and this cannot.
# Measured 2026-09-05 against the live API: `count` is honoured up to 1000 and
# `offset` is honoured *within* the first 1000 (offset=900 -> 100 rows,
# offset=999 -> 1 row), but offset=1000 returns zero rows even though the same
# payload reports `total_artist_count=10644578`. LB only computes the top 1000.
# Identical on /1/stats/sitewide/release-groups (total 20685468, served 1000).
#
# So unlike the Last.fm tag importer — whose 1000 was a page size we now page
# through — asking for more than this cannot be satisfied by any number of
# requests. Raise it only if ListenBrainz starts ranking deeper.
MAX_LIMIT = 1000

# Time windows the sitewide statistics endpoint accepts. `all_time` is the
# broadest (and the safe default); the rest narrow the ranking to recent
# listening. Anything outside this set is coerced to `all_time`.
SITEWIDE_RANGES = (
    "this_week", "this_month", "this_year",
    "week", "month", "quarter", "year", "half_yearly", "all_time",
)
DEFAULT_SITEWIDE_RANGE = "all_time"

# Orderings the explore/fresh-releases endpoint accepts; anything else is
# coerced to the default (chronological).
FRESH_SORTS = ("release_date", "artist_credit_name", "release_name", "confidence")
DEFAULT_FRESH_SORT = "release_date"
# The fresh-releases window is a number of days either side of today; clamp so
# a caller can't ask for an absurd span.
MAX_FRESH_DAYS = 90

# The release-group metadata endpoint takes many mbids per call; keep each
# request's CSV bounded so a big batch doesn't blow the URL length limit.
TAGS_BATCH = 50

# LB asks for polite use and signals headroom via X-RateLimit-* headers. A
# modest floor keeps us well-behaved even if a caller loops artists; the lane
# system carries it for consistency with the other clients. Discovery makes
# few requests, so this is rarely the binding constraint.
#
# Measured 2026-10-02 from the headers: X-RateLimit-Limit 30 with
# X-RateLimit-Reset-In under 10 — 30 requests per ~10 s window. The window
# here is what the limiter sleeps when the budget hits zero; at the
# RateLimiter default of 60 it parked a lane six times longer than LB asks.
#
# The floor is the gap between call STARTS (RateLimiter.acquire), so 0.25
# meant exactly 4/s on a busy lane -- over the 3/s window, spending it before
# the remaining-calls header could slow anything down. 0.35 is 1/3 s with the
# 5% margin the Discogs and MusicBrainz floors carry: 2.86/s per lane.
_LB_FLOOR = 0.35
_LB_WINDOW_SECONDS = 10
_RATE_PROFILE = dict(
    min_sleep=_LB_FLOOR, max_sleep=2.0, headroom=5,
    window_seconds=_LB_WINDOW_SECONDS,
)
# The header that tells the limiter how much of the window is left. Before
# 2026-10-02 no LB call passed it, so the headroom logic above never engaged.
_RATE_LIMIT_HEADER = "X-RateLimit-Remaining"


def _rank(value) -> float:
    """One API-supplied number, coerced, for use as a sort key.

    `value or 0` looks defensive and is not: a non-numeric is truthy, so it
    survives the `or` and reaches the comparison, where it raises
    `TypeError: '<' not supported between instances of 'str' and 'int'`
    inside the sort — taking the whole call out with it. Every caller here
    returns a list an importer walks, so the visible symptom is not a
    traceback but a silently empty result.

    Not hypothetical for this codebase: MusicBrainz has already returned
    `score` as a string (`musicbrainz._search_score` exists for that), and
    `deezer._count` carries the same guard for the same reason.

    A stringified number still ranks as that number; anything else ranks as 0
    rather than taking the sort down. float, not int, because a similarity
    score is fractional. `bool` is excluded rather than coerced, the same way
    `deezer._count` excludes it: `float(True)` is 1.0, which would rank a
    field carrying a flag above a real count of zero.
    """
    if isinstance(value, bool):
        return 0.0
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


class ListenBrainzClient(BaseClient):
    def __init__(
        self,
        user_agent: str,
        *,
        proxy_url: Optional[str] = None,
        rate_limit_profile: str = "default",
        proxy_ip_count: int = 1,
        connect_timeout: Optional[float] = None,
        read_timeout: Optional[float] = None,
        token: str = "",
    ):
        self._token = (token or "").strip()
        proxied = bool(proxy_url) and rate_limit_profile == "proxy"
        # One lane per proxy IP, token or not. The token rides ONLY the
        # popularity call (see top_tracks), the one endpoint that needs it:
        # sending it everywhere would bill the keyless charts, similar-
        # artists and genre traffic to the token's single budget, and
        # pacing everything as one identity would cut genre enrichment and
        # the importers to one lane. If LB counts a token's budget across
        # IPs, X-RateLimit-Remaining (fed to every lane's limiter below)
        # reports the shared figure, so each lane slows as it runs out.
        lane_count = max(1, proxy_ip_count) if proxied else 1
        kwargs = {
            "user_agent": user_agent,
            "rate_limiter_factory": lambda: RateLimiter(**_RATE_PROFILE),
            "lane_count": lane_count,
            "proxy_url": proxy_url,
        }
        if connect_timeout is not None:
            kwargs["connect_timeout"] = connect_timeout
        if read_timeout is not None:
            kwargs["read_timeout"] = read_timeout
        super().__init__(**kwargs)

    @property
    def has_token(self) -> bool:
        """Whether a user token is configured. Without one the popularity
        API answers 401 for all but a few cached artists, so callers skip
        it rather than spend a request on a known refusal."""
        return bool(self._token)

    def get_json(
        self,
        url: str,
        params: Optional[dict] = None,
        headers: Optional[dict] = None,
        rate_limit_header: Optional[str] = _RATE_LIMIT_HEADER,
    ) -> Optional[dict]:
        """BaseClient.get_json with LB's remaining-calls header fed to the
        lane's limiter by default, so it slows as the window runs out instead
        of finding out by 429. (labs.api sends no such header; that is safe
        because the limiter forgets a count once its window has passed.)"""
        return super().get_json(
            url, params=params, headers=headers,
            rate_limit_header=rate_limit_header,
        )

    def top_tracks(
        self,
        *,
        mbid: Optional[str] = None,
        name: Optional[str] = None,  # accepted for interface symmetry; unused
        limit: int = 10,
    ) -> list[RemoteTopTrack]:
        """Return an artist's most-streamed recordings, most popular first.

        Backed by GET /1/popularity/top-recordings-for-artist/{mbid}, which
        returns a bare JSON array of recording objects. LB's popularity API is
        MBID-only — there is no name lookup — so a call without `mbid` returns
        ``[]`` (the `name` parameter exists only to match the `top_tracks`
        contract the other sources share). Entries are sorted by
        ``total_listen_count`` descending (the API returns them sorted, but we
        re-sort defensively) and deduped by case-folded title so one song's
        live/alt recordings don't crowd out the limit. Returns ``[]`` on any
        failure, including LB's periodic under-load 500 (get_json -> None).
        """
        if not mbid:
            return []

        data = self.get_json(
            f"{API_BASE}/1/popularity/top-recordings-for-artist/{mbid}",
            headers=(
                {"Authorization": f"Token {self._token}"}
                if self._token else None
            ),
        )
        if not isinstance(data, list):
            return []

        recs = [
            r for r in data
            if isinstance(r, dict) and (r.get("recording_name") or "").strip()
        ]
        # Missing counts sort last (treated as 0). Stable sort preserves the
        # API's own order among equal counts.
        recs.sort(key=lambda r: _rank(r.get("total_listen_count")), reverse=True)

        out: list[RemoteTopTrack] = []
        seen: set[str] = set()
        for r in recs:
            title = r["recording_name"].strip()
            key = title.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(RemoteTopTrack(title=title, rank=len(out) + 1))
            if len(out) >= max(1, int(limit)):
                break
        return out

    def top_artists_sitewide(
        self, range_: str = DEFAULT_SITEWIDE_RANGE, limit: int = 25,
        *, offset: int = 0,
    ) -> list[dict]:
        """Return the most-scrobbled artists sitewide, most popular first.

        Backed by GET /1/stats/sitewide/artists, whose ``payload.artists`` is a
        ranking of ``{artist_name, artist_mbid, listen_count}``. Each entry is
        mapped to ``{"name", "mbid", "tags", "seed_artist"}`` — the shape
        ``_import_artist_list`` consumes. ListenBrainz leaves ``artist_mbid``
        empty for some entries (measured 2.8% across four ranges); those come
        back with ``mbid=None`` and **must not be resolved by name** — see
        R17 and ``sync._partition_by_identifier``. A popularity rank is not
        identity, and this chart carries no tag or seed to fall back on.

        ``range_`` selects the time window (see ``SITEWIDE_RANGES``); an
        unknown value falls back to ``all_time``. The request fetches
        ``offset + limit`` artists, capped at ``MAX_LIMIT``, and this returns
        the slice ``[offset : offset + limit]``.

        That cap is **ListenBrainz's ranking depth, not a page size** — the
        endpoint computes a top 1000 and serves nothing beyond it, so a window
        reaching past rank 1000 yields fewer than ``limit`` artists or none, and
        no amount of paging changes that (see ``MAX_LIMIT`` for the
        measurement). Returns ``[]`` on any failure or a response without a
        usable ``payload.artists`` array.
        """
        if range_ not in SITEWIDE_RANGES:
            range_ = DEFAULT_SITEWIDE_RANGE
        limit = max(1, int(limit))
        offset = max(0, int(offset))
        fetch = min(offset + limit, MAX_LIMIT)

        data = self.get_json(
            f"{API_BASE}/1/stats/sitewide/artists",
            params={"count": fetch, "range": range_},
        )
        if not isinstance(data, dict):
            return []
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return []
        artists = payload.get("artists")
        if not isinstance(artists, list):
            return []

        out: list[dict] = []
        for item in artists:
            if not isinstance(item, dict):
                continue
            name = (item.get("artist_name") or "").strip()
            if not name:
                continue
            mbid = (item.get("artist_mbid") or "").strip() or None
            # Shape kept uniform with the other import paths so the resolver
            # takes one entry type. This chart has no tag and no seed -- it is
            # a popularity rank, which is exactly why R17 refuses to
            # name-resolve an entry that arrives without an MBID.
            out.append({
                "name": name, "mbid": mbid, "tags": [], "seed_artist": None,
            })
        return out[offset : offset + limit]

    def top_release_groups_sitewide(
        self, range_: str = DEFAULT_SITEWIDE_RANGE, limit: int = 25,
        *, offset: int = 0,
    ) -> list[dict]:
        """Return the most-listened albums sitewide, most popular first.

        Backed by GET /1/stats/sitewide/release-groups, whose
        ``payload.release_groups`` ranks ``{release_group_name,
        release_group_mbid, artist_name, artist_mbids, listen_count}``. Unlike
        the artist chart, this names actual albums — each usable entry is mapped
        to the **same dict shape ``fresh_releases`` emits** so it drops straight
        into the shared release-feed importer::

            {"name": artist_credit_name, "mbid": first credited mbid | None,
             "artist_mbids": [every usable credited mbid],
             "release_group_mbid": str, "release_name": release_group_name,
             "release_date": "", "tags": []}

        ``name`` is the release-group's *credit* string — for a multi-artist
        album ("A & B") it names the whole credit, not the anchor artist;
        ``artist_mbids`` (all credited mbids) lets the importer detect that case.
        ``release_date``/``tags`` are empty because the stats chart doesn't carry
        them (genres are fetched separately via ``release_group_tags``).
        Release-groups without both an artist name and a release-group mbid are
        dropped (nothing to add or want).

        ``range_`` selects the time window (see ``SITEWIDE_RANGES``; unknown →
        ``all_time``). As with ``top_artists_sitewide`` the request fetches
        ``offset + limit`` entries (capped at ``MAX_LIMIT`` — LB's ranking
        depth, which paging cannot reach past) and this returns the slice
        ``[offset : offset + limit]`` — a window past rank 1000 yields fewer than
        ``limit``, or none. Returns ``[]`` on any failure or a response without a
        usable ``payload.release_groups`` array.
        """
        if range_ not in SITEWIDE_RANGES:
            range_ = DEFAULT_SITEWIDE_RANGE
        limit = max(1, int(limit))
        offset = max(0, int(offset))
        fetch = min(offset + limit, MAX_LIMIT)

        data = self.get_json(
            f"{API_BASE}/1/stats/sitewide/release-groups",
            params={"count": fetch, "range": range_},
        )
        if not isinstance(data, dict):
            return []
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return []
        groups = payload.get("release_groups")
        if not isinstance(groups, list):
            return []

        out: list[dict] = []
        for item in groups:
            if not isinstance(item, dict):
                continue
            name = (item.get("artist_name") or "").strip()
            rg = (item.get("release_group_mbid") or "").strip()
            if not name or not rg:
                continue
            mbids = item.get("artist_mbids")
            clean_mbids = [
                s for m in (mbids if isinstance(mbids, list) else [])
                if isinstance(m, str) and (s := m.strip())
            ]
            out.append({
                "name": name,
                "mbid": clean_mbids[0] if clean_mbids else None,
                "artist_mbids": clean_mbids,
                "release_group_mbid": rg,
                "release_name": (item.get("release_group_name") or "").strip(),
                "release_date": "",
                "tags": [],
            })
        return out[offset : offset + limit]

    def fresh_releases(
        self, days: int = 7, *, sort: str = DEFAULT_FRESH_SORT,
        past: bool = True, future: bool = False,
    ) -> list[dict]:
        """Return recently released (and optionally upcoming) albums.

        Backed by GET /1/explore/fresh-releases/ (**note the trailing slash** —
        the slashless form 308-redirects, which costs a wasted round trip;
        ``get_json`` does follow it, query string intact, so this is a
        politeness/latency point rather than a correctness one),
        whose ``payload.releases`` lists releases across all of ListenBrainz for
        a ``days``-wide window. Each usable release is mapped to one dict::

            {"name": artist_credit_name, "mbid": first usable mbid | None,
             "artist_mbids": [every usable credited mbid],
             "release_group_mbid": str, "release_name": str,
             "release_date": str, "tags": list[str]}

        keyed the way ``_import_artist_list`` and the fresh-releases importer
        expect (``name``/``mbid`` for the artist, ``release_group_mbid`` for the
        album to want). ``name`` is the release's *credit* string — for a
        multi-artist release ("A & B") it names the whole credit, not the
        anchor artist; ``artist_mbids`` (all credited mbids) lets the importer
        detect that case. Releases without both an artist name and a
        release-group mbid are dropped (nothing to add or want). ``sort`` picks
        the ordering (see ``FRESH_SORTS``; unknown → chronological); ``past`` /
        ``future`` include already-out / upcoming releases. Returns ``[]`` on
        any failure or a response without a usable ``payload.releases`` array.
        """
        if sort not in FRESH_SORTS:
            sort = DEFAULT_FRESH_SORT
        days = max(1, min(int(days), MAX_FRESH_DAYS))

        data = self.get_json(
            f"{API_BASE}/1/explore/fresh-releases/",
            params={
                "days": days, "sort": sort,
                "past": str(bool(past)).lower(),
                "future": str(bool(future)).lower(),
            },
        )
        if not isinstance(data, dict):
            return []
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return []
        releases = payload.get("releases")
        if not isinstance(releases, list):
            return []

        out: list[dict] = []
        for r in releases:
            if not isinstance(r, dict):
                continue
            name = (r.get("artist_credit_name") or "").strip()
            rg = (r.get("release_group_mbid") or "").strip()
            if not name or not rg:
                continue
            mbids = r.get("artist_mbids")
            clean_mbids = [
                s for m in (mbids if isinstance(mbids, list) else [])
                if isinstance(m, str) and (s := m.strip())
            ]
            tags = r.get("release_tags")
            out.append({
                "name": name,
                "mbid": clean_mbids[0] if clean_mbids else None,
                "artist_mbids": clean_mbids,
                "release_group_mbid": rg,
                "release_name": (r.get("release_name") or "").strip(),
                "release_date": (r.get("release_date") or "").strip(),
                "tags": [t for t in tags if isinstance(t, str)]
                        if isinstance(tags, list) else [],
            })
        return out

    def release_group_tags(
        self, mbids: list[str], *, genres_only: bool = True,
    ) -> dict[str, list[str]]:
        """Return ListenBrainz genre tags for release-groups, keyed by mbid.

        Backed by GET /1/metadata/release_group/?release_group_mbids={csv}&inc=tag,
        which returns a dict keyed by release-group mbid; under each, ``.tag``
        holds ``release_group`` (album-specific) and ``artist`` (artist-level)
        tag lists. For each release-group the album-specific tags are preferred,
        falling back to the artist's when the album yields none usable (missing,
        empty, or filtered away by ``genres_only``). Tags are ordered
        by descending vote ``count`` and case-folded-deduped.

        With ``genres_only`` (the default) only tags carrying a ``genre_mbid``
        (canonical MusicBrainz genres) are kept, dropping freeform noise; set it
        False to keep every tag. Requests are batched (``TAGS_BATCH`` mbids per
        call). Release-groups with no usable tags are simply absent from the
        result; a failed batch contributes nothing (the others still land).
        Returns ``{}`` when given no mbids.
        """
        clean: list[str] = []
        seen_in: set[str] = set()
        for m in mbids:
            if not isinstance(m, str):
                continue
            m = m.strip()
            if m and m not in seen_in:
                seen_in.add(m)
                clean.append(m)
        if not clean:
            return {}

        out: dict[str, list[str]] = {}
        for start in range(0, len(clean), TAGS_BATCH):
            batch = clean[start : start + TAGS_BATCH]
            data = self.get_json(
                f"{API_BASE}/1/metadata/release_group/",
                params={"release_group_mbids": ",".join(batch), "inc": "tag"},
            )
            if not isinstance(data, dict):
                continue
            for rg, entry in data.items():
                genres = self._extract_genres(entry, genres_only)
                if genres:
                    out[rg] = genres
        return out

    @staticmethod
    def _extract_genres(entry: object, genres_only: bool) -> list[str]:
        """Pull the ordered genre list out of one metadata entry: the album's
        own tags when they yield usable genres, else the artist's
        (genre_mbid-only when `genres_only`). The fallback fires not just
        when the album has no tag list, but also when it has one that the
        `genres_only` filter empties (all freeform, e.g. "seen live")."""
        if not isinstance(entry, dict):
            return []
        tagblock = entry.get("tag")
        if not isinstance(tagblock, dict):
            return []

        def _names(tags: object) -> list[str]:
            if not isinstance(tags, list):
                return []
            entries = [t for t in tags if isinstance(t, dict)]
            entries.sort(key=lambda t: _rank(t.get("count")), reverse=True)
            names: list[str] = []
            seen: set[str] = set()
            for t in entries:
                if genres_only and not (t.get("genre_mbid") or "").strip():
                    continue
                name = (t.get("tag") or "").strip()
                if not name:
                    continue
                key = name.casefold()
                if key in seen:
                    continue
                seen.add(key)
                names.append(name)
            return names

        return (_names(tagblock.get("release_group"))
                or _names(tagblock.get("artist")))

    def similar_artists(
        self, mbid: str, limit: int = 25, *, offset: int = 0,
        algorithm: str = DEFAULT_SIMILAR_ALGORITHM,
    ) -> list[dict]:
        """Return artists ListenBrainz considers similar to `mbid`.

        Backed by the Labs similar-artists dataset (a bare JSON array ordered by
        descending similarity `score`). LB is seeded by MusicBrainz id — there
        is no name lookup — so a blank `mbid` returns ``[]``; the caller resolves
        a name to an mbid first (e.g. MusicBrainzClient.resolve_artist).

        Each entry is ``{"name", "mbid", "tags", "seed_artist"}`` — the same
        shape Last.fm's `similar_artists` returns and what
        `_import_artist_list` consumes — so the two providers' results union
        cleanly. Because LB is MBID-native, `mbid` is virtually always
        populated here (measured 100% across three seeds), unlike Last.fm.

        ``offset`` skips that many of the most-similar artists before the
        returned window, matching the Last.fm importer's semantics. There is no
        ``limit`` to send — the dataset returns a seed's whole neighbour list in
        one response — but that list is itself bounded by the ``limit_100`` baked
        into ``DEFAULT_SIMILAR_ALGORITHM``, so a seed yields at most 100
        neighbours however large ``limit`` is. Measured 2026-09-05: Radiohead
        returns exactly 100, and substituting ``limit_250``/``limit_500``/
        ``limit_1000`` into the algorithm string is rejected with HTTP 400 —
        LB publishes the dataset only at that depth. Returns ``[]`` on any
        failure or a non-array response.
        """
        mbid = (mbid or "").strip()
        if not mbid:
            return []
        limit = max(1, int(limit))
        offset = max(0, int(offset))

        data = self.get_json(
            f"{LABS_BASE}/similar-artists/json",
            params={"artist_mbids": mbid, "algorithm": algorithm},
        )
        if not isinstance(data, list):
            return []

        # The dataset is returned sorted by score desc; re-sort defensively so
        # our offset/window is on a stable ranking regardless of server order.
        entries = [e for e in data if isinstance(e, dict)]
        entries.sort(key=lambda e: _rank(e.get("score")), reverse=True)

        out: list[dict] = []
        for e in entries:
            name = (e.get("name") or "").strip()
            if not name:
                continue
            out.append({
                "name": name,
                "mbid": (e.get("artist_mbid") or "").strip() or None,
                "tags": [],
                # A similar-artist result is similar TO something; here the
                # seed is itself an MBID, which is a stronger constraint than
                # Last.fm's name-shaped one.
                "seed_artist": mbid,
            })
        return out[offset : offset + limit]
