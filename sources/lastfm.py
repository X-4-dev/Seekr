"""
Last.fm source client — artist *discovery*.

Unlike the discogs/musicbrainz/deezer clients, Last.fm is not a content
source: it never supplies albums or tracks and is not part of the sync
priority chain. It exists only to answer discovery questions that feed the
normal artist-add flow keyed on each artist's MusicBrainz id:
  - "who are the top artists for this tag?" (`tag.gettopartists`, e.g.
    'shoegaze', 'post-rock') — the tag importer.
  - "who is similar to this artist?" (`artist.getSimilar`) — the
    similar-artists importer.

Both answer with a ranked list of artists, each a name and an (often empty)
MusicBrainz id — the shape Lidarr's Last.fm import lists use. How deep that
list goes is the one place the two methods differ, and it is not our choice to
make: `tag.gettopartists` paginates and runs to six figures, while
`artist.getSimilar` serves 250 per seed and stops. See `PAGE_SIZE` and
`SIMILAR_MAX`.
"""

from __future__ import annotations

import html
import logging
import re
from typing import Optional

from . import BaseClient, RateLimiter, RemoteTopTrack

log = logging.getLogger(__name__)

# artist.getInfo bios arrive as HTML fragments that end with a "Read more on
# Last.fm" anchor followed by CC-BY-SA license boilerplate. Cut at the
# anchor, then strip the remaining tags — what's left is the prose.
_READ_MORE_RE = re.compile(r'<a href="https://www\.last\.fm/music/.*$', re.S)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _bio_to_text(raw: str) -> str:
    text = _READ_MORE_RE.sub("", raw)
    text = _HTML_TAG_RE.sub("", text)
    return html.unescape(text).strip()

API_BASE = "https://ws.audioscrobbler.com/2.0/"
SOURCE_NAME = "lastfm"

# tag.gettopartists caps a single *page* at 1000 results — but it does
# paginate, so the ranking itself is not capped at all. Measured 2026-09-05:
# tag "rock" reports `@attr.total=126339` over `totalPages=127`, and page 11
# returns real artists. This is a page size, not a ceiling; `top_artists_for_tag`
# walks pages when the requested window reaches past the first one.
PAGE_SIZE = 1000

# artist.getSimilar is the opposite: a hard server-side ceiling of 250 that no
# parameter lifts. Measured 2026-09-05 on Radiohead, Metallica, Aphex Twin and
# The Beatles — limit=1000 and limit=5000 both return exactly 250, and `page=2`
# returns the same 250 rows as page 1 (the method does not paginate). Asking
# for more than this is silently truncated by Last.fm, so cap it here where the
# caller's docstring can say so.
SIMILAR_MAX = 250

# A tag fetch is one request per 1000 artists, so rate limiting is rarely the
# binding constraint — but we still route through the lane/proxy system for
# consistency with the other clients. Last.fm's own guidance is ~5 req/s;
# a modest floor stays well under that even if a caller loops tags.
_LASTFM_FLOOR = 0.25
_RATE_PROFILE_DEFAULT = dict(min_sleep=_LASTFM_FLOOR, max_sleep=2.0, headroom=5)
_RATE_PROFILE_PER_LANE = dict(min_sleep=_LASTFM_FLOOR, max_sleep=2.0, headroom=5)


class LastfmClient(BaseClient):
    def __init__(
        self,
        api_key: str,
        user_agent: str,
        *,
        proxy_url: Optional[str] = None,
        rate_limit_profile: str = "default",
        proxy_ip_count: int = 1,
        connect_timeout: Optional[float] = None,
        read_timeout: Optional[float] = None,
    ):
        self._api_key = api_key
        proxied = bool(proxy_url) and rate_limit_profile == "proxy"
        cfg = _RATE_PROFILE_PER_LANE if proxied else _RATE_PROFILE_DEFAULT
        lane_count = max(1, proxy_ip_count) if proxied else 1
        kwargs = {
            "user_agent": user_agent,
            "rate_limiter_factory": lambda: RateLimiter(**cfg),
            "lane_count": lane_count,
            "proxy_url": proxy_url,
        }
        if connect_timeout is not None:
            kwargs["connect_timeout"] = connect_timeout
        if read_timeout is not None:
            kwargs["read_timeout"] = read_timeout
        super().__init__(**kwargs)

    @property
    def enabled(self) -> bool:
        """The importer needs an API key. With the bundled fallback this is
        always true, but callers can still gate on it defensively."""
        return bool(self._api_key)

    def artist_bio(
        self, *, mbid: Optional[str] = None, name: Optional[str] = None,
    ) -> Optional[str]:
        """Fetch an artist's biography via artist.getInfo, as plain text.

        Looks up by MusicBrainz id when available (unambiguous), else by
        name. Returns None on transport failure, unknown artist, or an
        empty bio — Last.fm autogenerates pages for anything ever
        scrobbled, so empty bios are common. Attribution: the wiki text is
        CC-BY-SA; the caller's rendering links back to the artist's
        Last.fm page (built from the artist name) per the API terms.
        """
        params = {
            "method": "artist.getinfo",
            "api_key": self._api_key,
            "format": "json",
        }
        if mbid:
            params["mbid"] = mbid
        elif name and name.strip():
            params["artist"] = name.strip()
        else:
            return None

        data = self.get_json(API_BASE, params=params)
        if not data:
            return None
        bio = ((data.get("artist") or {}).get("bio") or {})
        raw = bio.get("content") or bio.get("summary") or ""
        return _bio_to_text(raw) or None

    def top_artists_for_tag(
        self, tag: str, limit: int = 25, *, offset: int = 0,
    ) -> list[dict]:
        """Return the top artists for a Last.fm tag.

        Each entry is ``{"name", "mbid", "tags", "seed_artist"}``. The
        MusicBrainz id is what the importer anchors on; measured fill is 92.9%
        across 1,600 entries, and the rest come back with ``mbid=None``.

        ``tags`` carries the tag that produced this entry. It is the reference
        set for an entry with no MBID (spec section 5.2) and it was in the
        caller's hands all along -- this method used to narrow its return to
        ``{"name", "mbid"}`` and throw it away, which is why the importers
        looked like they "supply only a name".

        ``offset`` skips that many of the most-popular artists before the
        returned window, so a caller can reach lesser-known artists further down
        the ranking. **There is no ceiling on how deep that window may sit**: a
        tag's ranking runs to six figures (measured: "rock" is 126,339 artists)
        and this pages through ``tag.gettopartists`` to reach it.

        The paging is lazy in both directions. A window that fits inside the
        first page — which is every default-sized import — is still one request
        for exactly ``offset + limit`` artists, unchanged. A deeper window jumps
        straight to the page containing ``offset`` (so ``offset=5000`` costs one
        request, not six) and then pulls whole ``PAGE_SIZE`` pages until the
        window is covered. Paging stops early on a short page, which is how the
        end of a tag announces itself, so a window past the end simply yields
        fewer than ``limit`` artists (or none).

        Returns ``[]`` on a transport failure or a response without a usable
        ``topartists.artist`` array (mirrors Lidarr's null-tolerant parser). A
        failure *part way through* paging is not fatal: the pages already in
        hand are windowed and returned, since a partial ranking is worth more to
        an importer than nothing.
        """
        tag = (tag or "").strip()
        if not tag:
            return []
        limit = max(1, int(limit))
        offset = max(0, int(offset))
        end = offset + limit

        # One page is enough for the overwhelming majority of imports; keep that
        # path byte-identical to the un-paged request it has always made (no
        # `page` param at all) and only reach for paging when the window
        # actually crosses the page boundary.
        paged = end > PAGE_SIZE
        per = PAGE_SIZE if paged else end
        page = offset // PAGE_SIZE + 1 if paged else 1
        # Rank of the first artist on the first page we ask for. The window is
        # cut relative to this, not to rank 0, because the pages above it were
        # never fetched.
        base = (page - 1) * PAGE_SIZE

        out: list[dict] = []
        seen = 0
        while True:
            params = {
                "method": "tag.gettopartists",
                "tag": tag,
                "limit": per,
                "api_key": self._api_key,
                "format": "json",
            }
            if paged:
                params["page"] = page

            got = self._parse_tag_page(self.get_json(API_BASE, params=params), tag)
            if got is None:
                break
            entries, raw = got
            out.extend(entries)
            seen += raw
            # A page thinner than we asked for is the end of the tag. `raw`
            # counts what Last.fm sent, not what parsed, so a page carrying a
            # junk entry or two doesn't read as the end of the ranking.
            if raw < per or base + seen >= end:
                break
            page += 1

        start = offset - base
        return out[start : start + limit]

    def _parse_tag_page(self, data, tag: str):
        """Map one ``tag.gettopartists`` body to ``(entries, raw_count)``.

        ``None`` means the response was unusable (transport failure or a body
        without a ``topartists.artist`` array) and paging should stop.
        ``raw_count`` is the length of the array Last.fm actually sent, which is
        what tells a short final page from a full one — ``len(entries)`` can't,
        because nameless and non-dict entries are dropped.
        """
        if not data:
            return None
        container = data.get("topartists")
        if not isinstance(container, dict):
            return None
        artists = container.get("artist")
        if not isinstance(artists, list):
            return None

        entries: list[dict] = []
        for item in artists:
            if not isinstance(item, dict):
                continue
            name = (item.get("name") or "").strip()
            if not name:
                continue
            mbid = (item.get("mbid") or "").strip() or None
            entries.append({
                "name": name,
                "mbid": mbid,
                # The reference set for an entry with no MBID. Costs nothing:
                # the caller already knew the tag, this just stops discarding
                # it at the boundary.
                "tags": [tag],
                "seed_artist": None,
            })
        return entries, len(artists)

    def similar_artists(
        self, artist: str, limit: int = 25, *, offset: int = 0,
    ) -> list[dict]:
        """Return the artists Last.fm considers similar to `artist`.

        Each entry is ``{"name", "mbid", "tags", "seed_artist"}``, ordered as
        Last.fm returns them (descending similarity). As with
        `top_artists_for_tag`, the MusicBrainz id is what the importer anchors
        on (measured 91-97% fill here); those without come back ``mbid=None``.

        ``seed_artist`` carries the artist this result is similar TO, which is
        a real constraint on identity for an entry with no MBID -- and another
        thing the old ``{"name", "mbid"}`` narrowing discarded.

        ``offset`` skips that many of the most-similar artists before the
        returned window, so a caller can reach lesser-known artists further down
        the ranking (``artist.getSimilar`` does not paginate, so this fetches
        ``offset + limit`` — capped at ``SIMILAR_MAX`` — and slices).

        Unlike the tag importer, that cap is **Last.fm's, not ours**, and no
        amount of paging lifts it: the method serves at most 250 similar
        artists per seed and ignores ``page`` entirely (see ``SIMILAR_MAX``).
        A window reaching past rank 250 therefore yields fewer than ``limit``
        artists, or none — asking for 500 gets you 250, from Last.fm.

        Returns ``[]`` on a transport failure or a response without a usable
        ``similarartists.artist`` array.
        """
        artist = (artist or "").strip()
        if not artist:
            return []
        limit = max(1, int(limit))
        offset = max(0, int(offset))
        fetch = min(offset + limit, SIMILAR_MAX)

        data = self.get_json(
            API_BASE,
            params={
                "method": "artist.getSimilar",
                "artist": artist,
                "limit": fetch,
                "api_key": self._api_key,
                "format": "json",
            },
        )
        if not data:
            return []

        container = data.get("similarartists")
        if not isinstance(container, dict):
            return []
        artists = container.get("artist")
        if not isinstance(artists, list):
            return []

        out: list[dict] = []
        for item in artists:
            if not isinstance(item, dict):
                continue
            name = (item.get("name") or "").strip()
            if not name:
                continue
            mbid = (item.get("mbid") or "").strip() or None
            out.append({
                "name": name,
                "mbid": mbid,
                "tags": [],
                # A similar-artist result is similar TO something.
                "seed_artist": artist,
            })
        return out[offset : offset + limit]

    def top_tracks(
        self,
        *,
        mbid: Optional[str] = None,
        name: Optional[str] = None,
        limit: int = 10,
    ) -> list[RemoteTopTrack]:
        """Return an artist's most-streamed tracks via artist.getTopTracks,
        most popular first.

        Looks up by MusicBrainz id when available (unambiguous), else by
        name with ``autocorrect=1`` so redirected artist names fold onto
        their canonical page. Popularity is discovery data, not
        sync-integrity data, so this never raises: a transport failure, an
        error payload ({"error": 6, ...} fails the container check), or no
        usable input all return ``[]``.
        """
        params = {
            "method": "artist.gettoptracks",
            "api_key": self._api_key,
            "format": "json",
            "limit": max(1, min(int(limit), PAGE_SIZE)),
            "autocorrect": 1,
        }
        if mbid:
            params["mbid"] = mbid
        elif name and name.strip():
            params["artist"] = name.strip()
        else:
            return []

        data = self.get_json(API_BASE, params=params)
        if not data:
            return []

        container = data.get("toptracks")
        if not isinstance(container, dict):
            return []
        tracks = container.get("track")
        if not isinstance(tracks, list):
            return []

        out: list[RemoteTopTrack] = []
        for item in tracks:
            if not isinstance(item, dict):
                continue
            title = (item.get("name") or "").strip()
            if not title:
                continue
            out.append(RemoteTopTrack(title=title, rank=len(out) + 1))
        return out
