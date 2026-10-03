"""
MusicBrainz source client.

MB has a strict 1 req/sec limit. We respect this with a 1.05s gap between
calls in the rate limiter, and use long-form User-Agent headers per their TOS.
"""

from __future__ import annotations

import logging
import re
from typing import Iterator, Optional

from matching import normalize_title

from .lookupcache import cached_lookup

from . import (
    BaseClient,
    RateLimiter,
    RemoteAlbum,
    RemoteTrack,
    SourceUnavailable,
    # Imported for use below AND deliberately re-exported: barcode_variants
    # moved to sources/__init__.py once the Discogs barcode route needed it
    # too, and `from sources.musicbrainz import barcode_variants` stays valid.
    barcode_variants,
)

log = logging.getLogger(__name__)

API_BASE = "https://musicbrainz.org/ws/2"
SOURCE_NAME = "musicbrainz"

# How many of a release group's releases fetch_tracks will try before giving
# up. Empty-media releases are common and the ranked-best one is frequently
# among them, but a group can carry dozens; at MB's 1 req/s floor, walking all
# of them would stall the sync on one album. Three covers the observed cases
# while capping the worst album at four requests.
_MAX_RELEASE_ATTEMPTS = 3


class MusicBrainzError(RuntimeError):
    """Raised when an MB call that should have data fails at the transport
    layer. Lets sync_artist distinguish 'transport failed' from 'artist
    legitimately has no release groups' — the latter is a 200 OK with
    an empty list and should NOT raise."""

# Map MB primary-type to our vocabulary.
_PRIMARY_MAP = {
    "album":     "Album",
    "single":    "Single",
    "ep":        "EP",
    "broadcast": "Other",
    "other":     "Other",
}

# Secondary types are more specific than primary; when present, they win.
# Maps MB's secondary-type names to our vocabulary.
_SECONDARY_MAP = {
    "Compilation":     "Compilation",
    "Live":            "Live",
    "Soundtrack":      "Soundtrack",
    "Remix":           "Remix",
    "Demo":            "Demo",
    "Mixtape/Street":  "Mixtape",
    "DJ-mix":          "Mixtape",
    "Interview":       "Other",
    "Spokenword":      "Other",
    "Audio drama":     "Other",
    "Audiobook":       "Other",
    "Field recording": "Other",
}

# Per-IP floor: MB documents 1 req/sec PER IP, and is strict about it. We
# stay at the documented floor per-IP and let a rotating proxy multiply the
# aggregate rate by spreading requests across N IPs. (The probe showed MB
# was being generous in practice — sustained ~160/min per IP — but we don't
# need to push it.)
#
# 1.05, not 1.0: the limiter keeps the floor as the gap between call starts
# (since 2026-10-03), so a busy lane sends exactly one call per floor, and MB
# answers anything over 1/s with 503s.
_MB_PER_IP_FLOOR = 1.05

# Rate limiter profiles. 'default' = single-IP citizen mode (one lane).
# 'proxy' = one lane per upstream IP (lane_count = PROXY_IP_COUNT), each lane a
# persistent connection throttled at the per-IP floor. A lane pins to one exit
# IP behind a connection-bound sticky proxy, so there is no division by IP
# count — per-lane throttling caps each IP directly.
_RATE_PROFILE_DEFAULT = dict(min_sleep=_MB_PER_IP_FLOOR, max_sleep=2.0, headroom=0)
_RATE_PROFILE_PER_LANE = dict(min_sleep=_MB_PER_IP_FLOOR, max_sleep=2.0, headroom=0)
# Talking to the local forwarder, not musicbrainz.org. Lookups and browses are
# served from local Postgres, so the per-IP floor no longer applies -- it exists
# to protect MusicBrainz from us, and we are no longer asking MusicBrainz.
#
# MEASURED 2026-08-28 against the deployed mirror (8 vCPU, on-box load sweep, so
# no network in the way). The number below is 20 req/s:
#
#     offered   achieved   p50 (release lookup, full inc=)
#        2/s       2.0/s      85 ms   <- idle reference
#       20/s      19.9/s      86 ms   <- this profile: indistinguishable from idle
#       40/s      39.5/s     115 ms
#       80/s      48.0/s    2283 ms   <- saturated
#
# The hard ceiling is ~47 req/s for lookups (~66/s for browses), and it is the
# MIRROR, not the forwarder: driving :5000 directly plateaus at the same rate,
# and the forwarder sits at 0.01% CPU while the web service and Postgres take
# 230% and 192%. At saturation the box's load average passes its core count, so
# it is queueing, not merely busy.
#
# 20 req/s therefore costs the mirror nothing measurable while leaving ~2.4x
# headroom. Worth knowing before raising it: with 3 beets installs at their own
# 4 req/s ceiling, the aggregate is ~32 req/s, about 68% of that ceiling -- and
# nothing enforces an aggregate limit, so the remaining headroom is the only
# thing absorbing a burst.
_RATE_PROFILE_LOCAL = dict(min_sleep=0.05, max_sleep=0.5, headroom=0)

# Connections to the mirror, sharing that one 20/s budget (see
# _local_profile). One connection could not spend it: a lane is held for the
# whole call, and RateLimiter sleeps the floor before every call, so each
# request cost the floor PLUS the mirror's ~85 ms answer, one after another.
# MEASURED 2026-10-02 against an 85 ms fake mirror at the 20/s floor: 1 lane
# 7.0 req/s, 4 lanes 13.6 req/s (each lane: 0.2 s floor + 85 ms answer).
_MB_LOCAL_LANES = 4


def _local_profile(lanes: int) -> dict:
    """The mirror's limiter config for `lanes` connections sharing ONE
    budget: the floor is multiplied by the lane count, so N lanes together
    send at the single-lane rate, as DeezerClient's direct mode does."""
    return dict(_RATE_PROFILE_LOCAL,
                min_sleep=_RATE_PROFILE_LOCAL["min_sleep"] * max(1, lanes))


def _phrase(value: str) -> str:
    """`value` as a quoted Lucene phrase for an MB search query.

    Backslash first, then the quote: an unescaped `"` in a name like
    `"Weird Al" Yankovic` ends the phrase early and garbles the query, and a
    trailing backslash would escape the closing quote.
    """
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _search_score(artist: dict) -> int:
    """MB's search relevance for one hit, coerced.

    MB has historically returned `score` as a string, which sorts lexically
    ("9" above "80") and breaks max() against an int. One definition, because
    three call sites rank by it and they must rank identically.
    """
    try:
        return int(artist.get("score") or 0)
    except (TypeError, ValueError):
        return 0


def artist_detail_parts(doc: dict) -> list[str]:
    """The facts that tell two same-named artists apart, most general first.

    Three rows reading "Nirvana" are indistinguishable; "Group · US · 1980s
    Seattle grunge band" against "Group · GB · 1960s psychedelic band" is not.
    Every field here is already in the artist document MB returns for both a
    search and a lookup, so this costs no extra request.

    Parts, not a joined string: the template owns the separator, so the
    search path and the id-lookup path cannot drift about what it is. A
    missing or blank field is dropped rather than contributed as "" — the
    caller joins whatever it is handed, and an empty part renders as a
    trailing separator.
    """
    parts = []
    for value in (doc.get("type"),
                  (doc.get("area") or {}).get("name"),
                  doc.get("disambiguation")):
        text = (value or "").strip()
        if text:
            parts.append(text)
    return parts


# Artist-level URL relationships. main.py carries the release-group-level
# equivalents of these; the path segment differs and must not be loosened,
# because Discogs' artist / master / release id spaces overlap and are
# unrelated records (master 21070 and release 21070 have nothing to do with
# each other), so a regex that matched "some discogs URL with a number"
# would bind the wrong row. The optional locale segment is how MB stores
# localised links (deezer.com/en/artist/123).
#
# Identical to the expressions probe_mb_url_rels.py used to measure Stage 1b
# coverage at 82.5% Deezer / 90.0% Discogs.
_DEEZER_ARTIST_URL_RE = re.compile(
    r"deezer\.com/(?:[a-z]{2}/)?artist/(\d+)", re.IGNORECASE)
_DISCOGS_ARTIST_URL_RE = re.compile(
    r"discogs\.com/(?:[a-z]{2}/)?artist/(\d+)", re.IGNORECASE)
_SPOTIFY_ARTIST_URL_RE = re.compile(
    r"open\.spotify\.com/(?:[a-z-]+/)?artist/([A-Za-z0-9]+)", re.IGNORECASE)

# RELEASE-level links, for A5 stage 1c. Kept apart from the master expression
# on purpose: Discogs' master and release id spaces OVERLAP and resolve to
# unrelated records (master 21070 is The Cure's 'Killing An Arab'; release
# 21070 is a Maas record), so a caller that wants a release must be told which
# it got. The URL tail is `\d+` followed by an optional slug -- Discogs serves
# `/release/249504-Artist-Title` as well as the bare id.
_DISCOGS_RELEASE_URL_RE = re.compile(
    r"discogs\.com/(?:[a-z]{2}/)?release/(\d+)", re.IGNORECASE)
_DISCOGS_MASTER_URL_RE = re.compile(
    r"discogs\.com/(?:[a-z]{2}/)?master/(\d+)", re.IGNORECASE)


def _credited_artist(entity: dict) -> dict:
    """The first artist credited on a recording or release, or {}."""
    credits = entity.get("artist-credit") or []
    if not credits:
        return {}
    return (credits[0] or {}).get("artist") or {}


def _normalize_release(release: dict) -> Optional[dict]:
    """Flatten one MB release into the shape identification consumes.

    Returns None unless the release names an artist. Stage 1's entire purpose
    is to read an artist id off a release found by identifier, so a release
    with no credit is not an answer — which is also how the probe counted
    "answered", and this must agree with it.
    """
    artist = _credited_artist(release)
    if not release.get("id") or not artist.get("id"):
        return None
    return {
        "recording_id": None,
        "release_id": release["id"],
        "release_group_id": (release.get("release-group") or {}).get("id"),
        "artist_id": artist["id"],
        "artist_name": artist.get("name"),
        "title": release.get("title"),
    }


def _duration_seconds(track: dict) -> Optional[int]:
    """A MusicBrainz track's duration in seconds.

    MB reports `length` in MILLISECONDS, and that is the whole hazard: read
    as seconds every value is 1000x too large and agrees with nothing, which
    is worse than an absent duration because it looks like data.

    Falls back to the recording's length — a track can carry none while the
    recording it points at does. Rounds rather than truncating, because MB
    stores real measured lengths against sources that store whole seconds,
    and truncation biases every comparison the same way.

    None for absent or unusable, never 0.
    """
    for value in (track.get("length"),
                  (track.get("recording") or {}).get("length")):
        try:
            ms = int(value)
        except (TypeError, ValueError):
            continue
        if ms > 0:
            # Half-UP explicitly. The stdlib `round` is banker's rounding, so
            # 224500 ms would give 224 rather than 225 — harmless against
            # stage 3's tolerance, but a surprise sitting under a docstring
            # that says "rounds", and one nobody would look for twice.
            return int(ms / 1000.0 + 0.5)
    return None


class MusicBrainzClient(BaseClient):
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
        api_base: Optional[str] = None,
        local_lanes: Optional[int] = None,
    ):
        self.api_base = (api_base or API_BASE).rstrip("/")

        # Pointing at the local forwarder changes three things at once, and all
        # three follow from the same fact: we are no longer talking to
        # musicbrainz.org.
        #
        #   * No proxy. The forwarder is a TAILNET address; routing it through
        #     the VPN rotator is wrong and would fail. The forwarder reaches
        #     upstream through the proxy itself, for the searches that need it.
        #   * A few lanes on ONE budget. Lanes exist to spread load across exit
        #     IPs, and there is exactly one forwarder, so they buy no
        #     diversity -- but a single lane cannot even spend the budget (see
        #     _MB_LOCAL_LANES). The floor is split between them, so the
        #     aggregate rate is unchanged.
        #   * Faster pacing. The per-IP floor protects musicbrainz.org from us;
        #     lookups and browses now come from local Postgres, and the
        #     forwarder enforces the upstream ceiling on everyone's behalf.
        #: Public because the rate floor that applies depends on it and the
        #: two differ by 20x: against a mirror the budget being spent is the
        #: operator's own box, not musicbrainz.org's 1 req/sec.
        self.local = local = self.api_base != API_BASE
        if local:
            proxy_url = None
        proxied = bool(proxy_url) and rate_limit_profile == "proxy"
        if local:
            lane_count = max(1, local_lanes or _MB_LOCAL_LANES)
            cfg = _local_profile(lane_count)
        else:
            cfg = _RATE_PROFILE_PER_LANE if proxied else _RATE_PROFILE_DEFAULT
            lane_count = max(1, proxy_ip_count) if proxied else 1
        #: Scales a configured floor onto the lanes sharing the mirror's one
        #: budget (see set_rate_floor). 1 against musicbrainz.org, where each
        #: lane is its own exit IP and the floor is per lane already.
        self._floor_lane_multiplier = lane_count if local else 1
        kwargs = {
            "user_agent": user_agent,
            "rate_limiter_factory": lambda: RateLimiter(**cfg),
            "lane_count": lane_count,
            "proxy_url": proxy_url,
            # On DIRECT connections, MB's TLS terminator aggressively closes
            # pooled connections under load, causing intermittent SSL
            # WRONG_VERSION_NUMBER errors when urllib3 sends on a half-closed
            # socket — so we force a fresh handshake per request (negligible
            # at MB's 1 req/sec floor).
            #
            # Through a PROXY this backfires: Connection: close means a new
            # CONNECT tunnel + full TLS handshake on every request, which
            # multiplies connection-setup load on the rotator and is exactly
            # when a flaky proxy returns plaintext errors (reproducing the
            # same WRONG_VERSION_NUMBER) or stalls the handshake (surfacing as
            # connect-phase timeouts). So keep keepalive only when proxied.
            "disable_keepalive": proxy_url is None,
            # Applied to every lane's session by BaseClient.
            "default_headers": {"Authorization": f"Bearer {token}"} if token else None,
        }
        if connect_timeout is not None:
            kwargs["connect_timeout"] = connect_timeout
        if read_timeout is not None:
            kwargs["read_timeout"] = read_timeout
        super().__init__(**kwargs)

    def set_rate_floor(self, seconds: Optional[float]) -> None:
        """Re-floor the lanes, reading `seconds` against the mirror as the
        rate of ALL lanes together.

        RATE_FLOOR_MUSICBRAINZ_LOCAL means "this many seconds between calls
        to my mirror", the only figure an operator can reason about against
        the mirror's measured ceiling; scaling by the lane count makes it
        mean that however many lanes share it. Against musicbrainz.org the
        multiplier is 1 and this is the base class unchanged. None reverts to
        the compiled default, which was already scaled at construction.
        """
        if seconds is not None:
            seconds = seconds * self._floor_lane_multiplier
        super().set_rate_floor(seconds)

    def _url(self, path: str) -> str:
        """Absolute URLs pass through; everything else hangs off api_base.

        One definition, because four call sites used to interpolate the module
        constant directly and an override applied to three of four would be worse
        than no override at all.
        """
        return path if path.startswith("http") else f"{self.api_base}{path}"

    def get(self, path: str, params: Optional[dict] = None) -> Optional[dict]:
        merged = {"fmt": "json"}
        if params:
            merged.update(params)
        url = self._url(path)
        return self.get_json(url, params=merged)

    def get_strict(self, path: str,
                   params: Optional[dict] = None) -> Optional[dict]:
        """`get`, but telling "MB answered 404" apart from "MB did not
        answer".

        Returns the body, **None only for a 404**, and raises
        SourceUnavailable for a 5xx, a transport failure, a non-JSON body or
        a throttle that outlived its retry. `get` maps all of those to None,
        which is right for a sync loop that skips the record and wrong
        anywhere a "not found" is read as *evidence*. See
        BaseClient.get_json_strict.
        """
        merged = {"fmt": "json"}
        if params:
            merged.update(params)
        url = self._url(path)
        return self.get_json_strict(url, params=merged)

    # ------------------------------------------------------------------
    # Artist resolution
    # ------------------------------------------------------------------

    def resolve_artist(self, name: str) -> Optional[str]:
        """Resolve an artist name to an MB artist id (UUID).

        Matching uses normalize_title (the codebase's accent/ligature/
        punctuation folding) rather than a raw .lower() compare, so curly vs
        straight quotes, en-dash vs hyphen, and accent differences between
        our tags and MB's catalog still match. Among name matches, the
        highest search `score` wins. With no normalized match the top hit is
        a guess — MB already sorts by score, so we keep the best-scoring
        result but log it so the pick is auditable rather than silent.

        (This mirrors the Deezer resolve_artist fix. For the collection
        importer mb_id comes from tags and bypasses this path; it's still
        used by any add-by-name flow.)
        """
        data = self.get(
            "/artist",
            params={"query": f'artist:{_phrase(name)}', "limit": 10},
        ) or {}

        artists = data.get("artists") or []
        if not artists:
            return None

        target = normalize_title(name)
        exact = [
            a for a in artists
            if normalize_title(a.get("name") or "") == target
        ]
        if exact:
            return max(exact, key=_search_score).get("id")

        best = max(artists, key=_search_score)
        log.warning(
            "MB resolve_artist: no normalized name match for %r; "
            "best-effort pick %r (id=%s, score=%s)",
            name, best.get("name"), best.get("id"), best.get("score"),
        )
        return best.get("id")

    def search_artist_candidates(self, name: str) -> list[dict]:
        """Every candidate for `name`, ranked, with the exact-match verdict.

        `resolve_artist` answers the same search with a single id: whichever
        exact-name entity scores highest. MusicBrainz deliberately holds
        distinct entities of the same name, so when more than one exact match
        exists that answer is a coin flip between real artists — and the
        evidence that it was a coin flip is thrown away. This returns the
        whole ranked list instead, each entry carrying `exact`, so a caller
        can see the ambiguity and decide rather than be handed a guess.

        Deliberately returns the near matches too, not just the exact ones:
        with no exact match a caller falls back to the best-scoring hit
        exactly as `resolve_artist` does, and dropping them here would force
        a second search. MusicBrainz is capped at 1 req/sec, so this method
        exists precisely so that detecting ambiguity costs nothing — one
        request, the same one `resolve_artist` was already making. Call this
        OR `resolve_artist`, never both.

        Sorted by MB's `score`, descending; ties keep MB's own order, so
        `candidates[0]` is the same pick `resolve_artist` would have made.
        """
        data = self.get(
            "/artist",
            params={"query": f'artist:{_phrase(name)}', "limit": 10},
        ) or {}
        artists = data.get("artists") or []

        target = normalize_title(name)
        out = [
            {
                "mb_id": a["id"],
                "name": a.get("name") or "",
                "score": _search_score(a),
                # Rendered into log lines and an operator-facing report, so
                # a missing comment must read as blank, not as "None".
                "disambiguation": a.get("disambiguation") or "",
                "exact": normalize_title(a.get("name") or "") == target,
            }
            for a in artists if a.get("id")
        ]
        out.sort(key=lambda c: c["score"], reverse=True)
        return out

    def release_group_titles(
        self, mb_artist_id: str, limit: int = 100,
    ) -> set[str]:
        """Normalized release-group titles for an artist — a bounded probe.

        Deliberately NOT `list_albums`, which paginates to completion and
        raises `MusicBrainzError` on failure. Both differences are wrong for
        this job and right for that one:

        - **One page.** This exists to test whether a candidate's catalogue
          overlaps an artist's, and an ambiguous add probes several
          candidates at MB's 1 req/sec floor. Walking a 900-release
          discography to answer "do any of these titles match" would turn a
          three-second decision into minutes.
        - **Never raises.** `list_albums` raises because a truncated
          discography gets written to the database, which is silent data
          loss. Nothing here is written: a failed probe is missing evidence,
          and missing evidence means the caller refuses to attach an id at
          all. Returning an empty set says exactly that.

        Titles are folded with `matching.normalize_title`. The caller must
        fold the artist's own catalogue with the same function or the two
        sides will never match — `artistresolve.choose_by_overlap`
        deliberately does no folding of its own, so this is the only place
        the two sides can be made to agree.
        """
        data = self.get(
            "/release-group",
            params={"artist": mb_artist_id, "limit": limit, "offset": 0},
        )
        if not data:
            return set()
        titles = set()
        for rg in data.get("release-groups") or []:
            norm = normalize_title(rg.get("title") or "")
            # normalize_title empties symbol-only titles ("+", "( )"); an
            # empty string would match the other side's empty string and
            # count as overlap that does not exist.
            if norm:
                titles.add(norm)
        return titles

    def release_group_count(self, mb_artist_id: str) -> int:
        """How many release groups MusicBrainz holds for an artist.

        The cheapest question MB will answer about a catalogue: ask for one
        release group and read `release-group-count`, which is the TOTAL, not
        the page. So this costs one request and does not depend on a page
        size the way counting `release_group_titles` would — an artist with
        1042 release groups and one with 100 must not both come back as 100.

        Used to tell a real artist from a namesake that shares nothing but
        the name. When MusicBrainz holds four entities called "The Beatles",
        three of them a parody, a doo-wop group and a SiIvaGunner
        collaboration, the catalogue sizes say which is which and the name
        does not.

        Never raises, and answers `0` for both "no releases" and "the probe
        failed" — deliberately, because the caller treats them identically:
        neither is evidence that this candidate is the artist. The sibling
        `release_group_titles` documents the same reasoning at length.
        """
        try:
            data = self.get(
                "/release-group",
                params={"artist": mb_artist_id, "limit": 1, "offset": 0},
            )
        except Exception:
            log.warning(
                "MB release-group count probe failed for %s", mb_artist_id)
            return 0
        if not data:
            return 0
        try:
            return max(0, int(data.get("release-group-count") or 0))
        except (TypeError, ValueError):
            return 0

    # ------------------------------------------------------------------
    # Stage 1 — release-first lookup by a global identifier
    #
    # These never ask "who is the artist called X?". They ask which artist
    # id's catalogue contains a release we can already attribute to this
    # artist, keyed on an identifier that is the same in every namespace.
    # Every answer is a hypothesis until Stage 2 corroborates it.
    # ------------------------------------------------------------------

    @cached_lookup()
    def release_by_isrc(self, isrc: str) -> Optional[dict]:
        """The artist credited with the recording carrying this ISRC.

        Measured 96.7% answered at n=30, agreeing with beets' own record on
        26 of 27 checkable cases.

        An ISRC identifies a RECORDING, not a release, so `release_id` and
        `release_group_id` are None here and the credit is the *track's*.
        That credit can be a featured guest rather than the album artist —
        measured: 2 of the first 3 ISRCs probed returned a collaborator —
        which is exactly why corroboration is mandatory and why this returns
        a hypothesis rather than an identity.

        Returns None when MB holds no such ISRC; raises SourceUnavailable
        when MB did not answer, because a refusal derived from an outage
        would delete a real artist further up the add path.
        """
        key = (isrc or "").strip().upper().replace("-", "")
        if not key:
            return None
        body = self.get_json_strict(
            self._url(f"/isrc/{key}"),
            params={"fmt": "json", "inc": "artist-credits"},
        )
        if not body:
            return None
        for recording in body.get("recordings") or []:
            artist = _credited_artist(recording)
            if artist.get("id"):
                return {
                    "recording_id": recording.get("id"),
                    "release_id": None,
                    "release_group_id": None,
                    "artist_id": artist["id"],
                    "artist_name": artist.get("name"),
                    "title": recording.get("title"),
                }
        return None

    def _search_release(self, query: str) -> Optional[dict]:
        """First credited release matching a Lucene query, normalized.

        MB's search endpoint has no 404: a miss is a 200 carrying an empty
        list. So a None from get() here is unambiguously an outage and must
        raise — returning it as "not found" would turn a 503 into evidence.
        """
        body = self.get("/release", params={"query": query, "limit": 5})
        if body is None:
            raise SourceUnavailable(
                f"musicbrainz: release search did not answer ({query})")
        for release in body.get("releases") or []:
            normalized = _normalize_release(release)
            if normalized:
                return normalized
        return None

    @cached_lookup()
    def release_by_barcode(self, barcode: str) -> Optional[dict]:
        """The release carrying this barcode, trying each padding variant.

        Measured 96.7% answered at n=30, agreeing on 28 of 29.
        """
        for variant in barcode_variants(barcode):
            found = self._search_release(f"barcode:{variant}")
            if found:
                return found
        return None

    @cached_lookup()
    def release_by_catno_label(
        self, catno: str, label: str,
    ) -> Optional[dict]:
        """The release matching a catalogue number on a given label.

        Both terms are required: a catalogue number alone collides across
        labels ("001" is thousands of releases). Measured 76.7% answered at
        n=30 and 23 of 23 agreeing — the lowest reach of the MB routes and
        the highest precision.

        Terms are quoted because catalogue numbers contain spaces ("WAP 300")
        and would otherwise parse as two Lucene terms and match elsewhere.
        """
        catno = (catno or "").strip()
        label = (label or "").strip()
        if not catno or not label:
            return None
        return self._search_release(
            f'catno:{_phrase(catno)} AND label:{_phrase(label)}')

    # ------------------------------------------------------------------
    # Stage 1b — follow a proved id to an editor-curated link
    # ------------------------------------------------------------------

    @cached_lookup()
    def artist_url_rels(self, mb_artist_id: str) -> dict:
        """Sibling Deezer / Discogs / Spotify ids MB links to this artist.

        Stage 1 reaches MusicBrainz for 97.8% of owned artists but Deezer for
        only 67.6% and Discogs for 76%. Once an MB id is *proved*, MB's own
        URL relationships close most of that gap without a name search —
        measured 82.5% Deezer / 90.0% Discogs at n=80.

        Name-free, and still a hypothesis: an editor's link is evidence, not
        proof, so the result goes through Stage 2 like everything else.

        Always returns all three keys. An artist with no links is a real
        answer — collapsing that to None would invite a caller to retry an
        artist that will never have one. A transport failure raises instead,
        because "MB did not answer" and "MB says there is no link" send the
        caller in opposite directions.
        """
        found: dict = {"deezer_id": None, "discogs_id": None,
                       "spotify_id": None}
        if not mb_artist_id:
            return found

        body = self.get(
            f"/artist/{mb_artist_id}", params={"inc": "url-rels"})
        if body is None:
            raise SourceUnavailable(
                f"musicbrainz: url-rels lookup for {mb_artist_id} "
                f"did not answer")

        for relation in body.get("relations") or []:
            resource = ((relation.get("url") or {}).get("resource")) or ""
            if found["deezer_id"] is None:
                match = _DEEZER_ARTIST_URL_RE.search(resource)
                if match:
                    found["deezer_id"] = int(match.group(1))
            if found["discogs_id"] is None:
                match = _DISCOGS_ARTIST_URL_RE.search(resource)
                if match:
                    found["discogs_id"] = int(match.group(1))
            if found["spotify_id"] is None:
                match = _SPOTIFY_ARTIST_URL_RE.search(resource)
                if match:
                    found["spotify_id"] = match.group(1)
        return found

    def release_url_rels(self, mb_release_id: str) -> dict:
        """Discogs release/master ids MB links to ONE OF OUR RELEASES.

        `artist_url_rels` asks what an ARTIST links to, and is worth exactly
        one fact per artist because its key is the artist. This asks what a
        release we can name from our own tags links to, so it is one fact per
        RELEASE -- which is what makes it a second global key rather than a
        second opinion. Nothing here is a name search.

        It exists because `MIN_CORROBORATION` is 2 and Discogs' only other
        global key is the barcode, which this collection largely lacks: its
        releases are digital distributions a physical-media database never
        carried. **Measured (C106) at 36.2% of the stuck population against
        an 82.5% control of releases that DO carry a physical barcode** --
        so the mechanism is sound wherever Discogs holds the record, and the
        missing remainder is structurally absent rather than pending.

        Release and master are returned SEPARATELY. The two id spaces overlap
        and resolve to unrelated records, so a caller wanting a tracklist or
        an artist credit must follow only the release.

        A **404 is an answer** -- MusicBrainz does not hold that release, so
        no editor ever linked it -- and returns the empty result without
        raising. Every other failure raises SourceUnavailable, because "MB
        did not answer" and "MB says there is no link" send the caller in
        opposite directions.

        Deliberately NOT `@cached_lookup`-ed, unlike `artist_by_url`. Each
        release is asked at most once per artist and no two artists share
        one, so a cache here would carry every failure mode of a cache for
        no hit rate -- the same reason `artist_url_rels` has none.
        """
        found: dict = {"discogs_release_id": None, "discogs_master_id": None}
        mb_release_id = (mb_release_id or "").strip()
        if not mb_release_id:
            return found

        body = self.get_strict(
            f"/release/{mb_release_id}", params={"inc": "url-rels"})
        if body is None:
            return found

        for relation in body.get("relations") or []:
            resource = ((relation.get("url") or {}).get("resource")) or ""
            if found["discogs_release_id"] is None:
                match = _DISCOGS_RELEASE_URL_RE.search(resource)
                if match:
                    found["discogs_release_id"] = int(match.group(1))
            if found["discogs_master_id"] is None:
                match = _DISCOGS_MASTER_URL_RE.search(resource)
                if match:
                    found["discogs_master_id"] = int(match.group(1))
        return found

    @cached_lookup()
    def artist_by_url(self, url: str) -> Optional[dict]:
        """The MB artist an external URL is linked to, or None if unlinked.

        This is the Spotify route. Spotify carries no MusicBrainz ids, but MB
        editors link streaming services on *artist* pages far more
        consistently than on releases — measured 85.7% (n=56) and 75.3%
        (n=300) on two real playlists, against 26.7% for the album-level
        equivalent. One request turns a Spotify artist id into an
        authoritative MBID with no name ever being used.

        A 404 means no editor has linked that URL, which is an answer: those
        artists fall to the track bridge, never to a bare name search.
        """
        if not url:
            return None
        body = self.get_json_strict(
            self._url("/url"),
            params={"fmt": "json", "resource": url, "inc": "artist-rels"},
        )
        if not body:
            return None
        for relation in body.get("relations") or []:
            artist = relation.get("artist") or {}
            if artist.get("id"):
                return {
                    "artist_id": artist["id"],
                    "artist_name": artist.get("name"),
                }
        return None

    def search_artists(self, query: str, limit: int = 10) -> list[dict]:
        """Search for artists by name and return up to `limit` candidates.

        Results are sorted by MB score descending. Thumbnails are not
        available from the MB search API, so `thumb` is always None.
        `detail_parts` carries MB's type/area/disambiguation, which is what
        actually separates namesakes here — see `artist_detail_parts`.
        """
        data = self.get(
            "/artist",
            params={"query": f'artist:{_phrase(query)}', "limit": limit},
        ) or {}

        artists = data.get("artists") or []

        return [
            {
                "source": "musicbrainz",
                "source_artist_id": a["id"],
                "name": a.get("name", ""),
                "thumb": None,
                "detail_parts": artist_detail_parts(a),
            }
            for a in sorted(artists, key=_search_score, reverse=True)
            if a.get("id")
        ]

    # ------------------------------------------------------------------
    # Release group listing
    # ------------------------------------------------------------------

    @staticmethod
    def _classify(rg: dict) -> str:
        # Secondary types are more specific — prefer them when present.
        for sec in rg.get("secondary-types") or []:
            if sec in _SECONDARY_MAP:
                return _SECONDARY_MAP[sec]
        primary = (rg.get("primary-type") or "").lower()
        return _PRIMARY_MAP.get(primary, "Other")

    def list_albums(self, mb_artist_id: str) -> Iterator[RemoteAlbum]:
        """Yield release groups for an MB artist, paginating through all results.

        Raises MusicBrainzError on HTTP/transport failure so callers don't
        confuse "request failed" with "artist has no releases" — sync.py
        catches this and refuses to stamp synced_at. (Earlier versions
        returned silently on failure, which let a broken server-side type
        filter look identical to "artist has 0 release groups" across
        14k+ artists.)

        **A 404 on the first page yields nothing without raising**: MB's
        browse endpoint answers 404 for a well-formed MBID it does not hold,
        and an artist MB does not know is an ANSWER rather than an outage.
        Hence `get_strict`, not `get`: the latter maps 404, 500 and a read
        timeout all to None, so the two were indistinguishable and both
        raised. sync._catalogue_titles depends on the distinction — it
        abstains from a tie whenever a rival's catalogue could not be read,
        so a rival that provably is not an artist blocked the decision
        instead of losing it. A 404 at a later offset still raises: the
        first page answered, so the artist exists and the read is truncated.

        Filtering by release-type is done client-side in _classify rather
        than via the API's type= param: MB's browse endpoint does not
        accept pipe-delimited type lists, and the per-record cost of
        pulling and discarding the few categories we'd drop is negligible
        compared with the 1 req/sec floor.
        """
        offset = 0
        while True:
            try:
                data = self.get_strict(
                    "/release-group",
                    params={
                        "artist": mb_artist_id,
                        "limit": 100,
                        "offset": offset,
                    },
                )
            except SourceUnavailable as exc:
                raise MusicBrainzError(
                    f"MB /release-group request failed for artist={mb_artist_id} "
                    f"offset={offset}: {exc}"
                ) from exc
            if data is None:
                # A 404, and only a 404 — get_strict raises for everything
                # else. MB's browse endpoint answers 404 for a well-formed
                # MBID it does not hold, so at offset 0 this is MB saying
                # there is no such artist: an empty catalogue, not an unread
                # one.
                if offset == 0:
                    log.info(
                        "[musicbrainz] artist %s does not exist (404) — "
                        "empty catalogue, not an outage", mb_artist_id,
                    )
                    return
                # The first page answered, so the artist exists and a later
                # 404 is a read that stopped partway.
                raise MusicBrainzError(
                    f"MB /release-group returned 404 for artist={mb_artist_id} "
                    f"at offset={offset} after offset 0 answered — truncated "
                    f"read, not a missing artist"
                )

            groups = data.get("release-groups") or []

            if not groups:
                return

            # The result size is what tells "that was everything" apart from
            # "that was page 1 of 9". Treating a missing count as 0 would make
            # the offset check below pass immediately: the discography would be
            # truncated to this page, nothing would raise, and sync_artist would
            # stamp synced_at on the truncated result. An absent or non-numeric
            # count means we cannot know, so fail loudly like a dropped request.
            # (Only checked once we have groups — an empty page is the "artist
            # has no release groups" path above, which must not raise.)
            total = data.get("release-group-count")
            if not isinstance(total, int) or isinstance(total, bool):
                raise MusicBrainzError(
                    f"MB /release-group response for artist={mb_artist_id} "
                    f"offset={offset} has no usable release-group-count "
                    f"({total!r}) — cannot tell a complete listing from a "
                    f"truncated one"
                )

            for rg in groups:
                rtype = self._classify(rg)

                raw_date = rg.get("first-release-date") or ""
                year = int(raw_date[:4]) if raw_date[:4].isdigit() else None
                if year is not None and not (1900 <= year <= 2100):
                    year = None

                yield RemoteAlbum(
                    title=rg.get("title", "Unknown"),
                    year=year,
                    release_type=rtype,
                    thumb=None,
                    source_album_id=rg.get("id"),
                )

            offset += len(groups)
            if offset >= total:
                return

    # ------------------------------------------------------------------
    # Track fetching
    # ------------------------------------------------------------------

    def fetch_tracks(self, release_group_id: str,
                     strict: bool = False) -> Optional[list[RemoteTrack]]:
        """
        Fetch tracks for a release group, preferring the earliest Official
        release (which avoids reissue bonus tracks).

        Ranked releases are tried in order until one yields tracks. MB
        routinely carries a release whose `media` is empty next to a sibling
        in the same group holding the full tracklist — release group
        013fdcb2 ('Musica Poetica') ranks an empty 1976 Official release
        ahead of a sibling with 136 tracks. Taking only the top-ranked
        release and giving up left those albums with no tracks on every
        sync, which kept `tracks_synced_at` NULL and so kept their artists
        from ever stamping `synced_at`.

        The preference order is unchanged and the extra requests only happen
        when the better release yields nothing, so a healthy album still
        costs exactly two requests. Attempts are capped: a group can carry
        dozens of empty releases, and at MB's 1 req/s floor walking all of
        them would stall the sync on a single album.

        `strict=True` (the duration fill) raises SourceUnavailable when the
        source did not answer, instead of returning None as for "no such
        tracklist" -- an outage must not be recorded as a verdict.
        """
        get = self.get_strict if strict else self.get
        rg = get(
            f"/release-group/{release_group_id}",
            params={"inc": "releases"},
        )
        if not rg:
            return None

        releases = rg.get("releases") or []
        if not releases:
            return None

        # Prefer earliest Official release; fall back to earliest of any status.
        def _release_sort_key(r: dict) -> tuple:
            status = r.get("status") or ""
            date = r.get("date") or "9999"
            return (status != "Official", date)

        attempted = 0
        for release in sorted(releases, key=_release_sort_key):
            release_id = release.get("id")
            if not release_id:
                continue
            if attempted >= _MAX_RELEASE_ATTEMPTS:
                break
            attempted += 1
            tracks = self._tracks_from_release(release_id, strict=strict)
            if tracks:
                return tracks

        return None

    def _tracks_from_release(
        self, release_id: str, strict: bool = False,
    ) -> Optional[list[RemoteTrack]]:
        rel = (self.get_strict if strict else self.get)(
            f"/release/{release_id}",
            params={"inc": "recordings+media"},
        )
        if not rel:
            return None

        tracks: list[RemoteTrack] = []
        for medium in rel.get("media") or []:
            mn = medium.get("position", 1)
            try:
                mn = int(mn)
            except (TypeError, ValueError):
                mn = 1

            for track in medium.get("tracks") or medium.get("track-list") or []:
                pos_raw = track.get("position") or track.get("number") or 0
                try:
                    pos = int(pos_raw)
                except (TypeError, ValueError):
                    pos = 0

                title = (
                    track.get("title")
                    or (track.get("recording") or {}).get("title")
                    or "Unknown"
                )
                tracks.append(RemoteTrack(
                    medium_number=mn,
                    position=pos,
                    title=title,
                    duration_s=_duration_seconds(track),
                ))

        return tracks if tracks else None
