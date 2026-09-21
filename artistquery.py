"""What the operator typed into the Add box, turned into a source reference.

One box takes two kinds of input. Most of the time it is a name and the answer
is a ranked search across three sources; sometimes it is an id the operator
already holds — from a beets tag, from a browser tab open on the artist — and
the answer is exactly one artist. This module decides which, and never guesses
between them.

**The guard to understand before changing anything here.** Artist, release and
album ids are different id spaces that OVERLAP: `sourcelookup` already records
that Discogs "master 21070 and release 21070 are unrelated records". A pasted
release URL matched by a lazy `/(\\d+)/` therefore does not fail — it resolves
to a REAL artist, with a real name and a real thumbnail, and the wrong
discography is added with nothing on screen to suggest it. So every pattern
here matches its entity segment literally, and a recognised host carrying
anything other than an artist raises rather than falling through to a name
search.

**And the ruling that shapes the rest.** A bare integer is a valid artist id
on both Discogs and Deezer, and is also a plausible name (1975, 311, 10cc).
Nothing in the string picks a winner, so bare digits keep their existing
meaning and go to the name cascade. An operator who means an id says which.

No HTTP lives here. `lookup_artist` dispatches to `sourcelookup`, which
already owns the MBID guard and the miss-versus-outage distinction.
"""

from __future__ import annotations

import re
from typing import NamedTuple, Optional
from urllib.parse import quote

import sourcelookup
from sourcelookup import InvalidSourceId

MUSICBRAINZ = "musicbrainz"
DISCOGS = "discogs"
DEEZER = "deezer"

#: The one mapping from a source string to how it is written for a human —
#: used by the result row's badge, the outbound link's title, and the
#: endpoint's error messages. A second copy is how "MusicBrainz" becomes
#: "Musicbrainz" in one of the three.
LABEL = {
    MUSICBRAINZ: "MusicBrainz",
    DISCOGS: "Discogs",
    DEEZER: "Deezer",
}

_ARTIST_URLS = {
    MUSICBRAINZ: "https://musicbrainz.org/artist/{}",
    DISCOGS: "https://www.discogs.com/artist/{}",
    DEEZER: "https://www.deezer.com/artist/{}",
}


class SourceRef(NamedTuple):
    """One artist, named the way the Add form names it."""

    source: str
    source_artist_id: str


def label(source: Optional[str]) -> str:
    """The display name for a source. Unknown strings title-case rather than
    raising: this feeds a badge on a rendered page."""
    key = (source or "").lower()
    return LABEL.get(key, key.title())


def artist_url(source: Optional[str], source_id) -> Optional[str]:
    """The artist's page on its source, or None when one can't be built.

    Built here rather than in the templates because this module already knows
    how to take these URLs apart, and a builder that disagrees with its parser
    is a bug waiting for a paste.
    """
    template = _ARTIST_URLS.get((source or "").lower())
    if not template or source_id in (None, ""):
        return None
    return template.format(quote(str(source_id), safe=""))


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_PREFIXES = {
    "mb": MUSICBRAINZ,
    "mbid": MUSICBRAINZ,
    "musicbrainz": MUSICBRAINZ,
    "discogs": DISCOGS,
    "deezer": DEEZER,
}
_PREFIX_RE = re.compile(r"^([A-Za-z]+)\s*:\s*(.*)$")


def _host_patterns(domain: str) -> tuple[re.Pattern, re.Pattern]:
    """(does this name that source at all, the entity/id split) for one host.

    The host has to START where a host can start — at the beginning of the
    query or after a scheme's `//` — and any subdomain in front of it ends in
    a dot. A bare `discogs.com/` substring search also matches
    `evil-discogs.com/` and the middle of a sentence, and either one silently
    resolves a real, wrong artist — the whole failure this module exists to
    prevent, reached from the host side instead of the entity side.

    A URL inside another URL's query still matches, deliberately: a link
    copied out of a search result or a tracker arrives as
    `...?q=https://www.discogs.com/artist/125246`, and the artist it names is
    the one the operator meant. `&` therefore ends the id segment just as `?`
    and `#` do: a real wrapper never carries only the one parameter, so
    `...?q=https://www.discogs.com/artist/125246&sa=U&ved=2ahU` is the shape
    that actually arrives, and an id segment that swallowed `&sa=U` matched
    no id at all and refused the paste.

    The optional locale group is the segment Discogs and Deezer both carry
    (deezer.com/en/artist/1424, discogs.com/zh-CN/artist/125246), matched the
    same way `sourcelookup._DEEZER_ALBUM_URL_RE` matches it. It cannot
    swallow a real entity segment: it needs a slash after exactly two
    letters, or after a two-letter region tag on top of them.
    """
    host = rf"(?:^|//)(?:[A-Za-z0-9-]+\.)*{domain}/"
    return (
        re.compile(host, re.I),
        re.compile(
            host + r"(?:[a-z]{2}(?:-[a-z]{2})?/)?([a-z-]+)/([^/?#&\s]+)",
            re.I,
        ),
    )


_URL_SOURCES = (
    (MUSICBRAINZ, *_host_patterns(r"musicbrainz\.org")),
    (DISCOGS, *_host_patterns(r"discogs\.com")),
    (DEEZER, *_host_patterns(r"deezer\.com")),
)

#: A Discogs artist slug is "125246-Savage-2": the id is what precedes the
#: first hyphen, and nothing else. Anchored at the start of the segment so the
#: disambiguating trailing "2" can never be taken for the id.
_NUMERIC_ID_RE = re.compile(r"^(\d+)(?:-|$)")

#: The entity segments these three hosts actually use. Only used to decide
#: whether a refusal can name what the URL pointed at — never to decide
#: WHETHER to refuse, which is `entity != "artist"` and nothing else. A
#: segment missing from here is still refused; it is just described generically.
_KNOWN_ENTITIES = frozenset({
    "artist", "release", "release-group", "master", "label", "album",
    "track", "playlist", "recording", "work", "area", "series", "show",
    "podcast", "radio", "user", "profile", "search", "ws",
})


def _artist_id_from(source: str, segment: str) -> Optional[str]:
    """The artist id inside a URL segment or a prefix payload, or None."""
    segment = (segment or "").strip()
    if source == MUSICBRAINZ:
        # One validator for MBIDs in this codebase, and it is not a copy.
        return segment.lower() if sourcelookup.MB_UUID_RE.match(segment) else None
    match = _NUMERIC_ID_RE.match(segment)
    # Normalised, because the ref's id is echoed back in "Discogs has no
    # artist X" while the lookup itself goes out as int(X): un-normalised,
    # "discogs:0125246" queries 125246 and then reports the miss against
    # 0125246, which is an id the operator never typed and cannot look up.
    return str(int(match.group(1))) if match else None


def _parse_url(query: str) -> Optional[SourceRef]:
    """A pasted source URL as a ref. Raises when the host is one of ours and
    the rest of the URL is not an artist we can address."""
    for source, host_re, url_re in _URL_SOURCES:
        if not host_re.search(query):
            continue
        match = url_re.search(query)
        if not match:
            raise InvalidSourceId(
                f"That doesn't look like a {LABEL[source]} artist page.")
        entity, segment = match.group(1).lower(), match.group(2)
        if entity != "artist":
            # Only name the entity when it IS one. Discogs' legacy URL form
            # puts the title first — /Savage-Tonight/master/21070 — so the
            # slug lands in the entity group and the specific message becomes
            # "That's a Discogs savage-tonight page", which describes nothing
            # the operator can act on. The generic sentence is the honest one:
            # we could not find an artist in this URL. Both refuse, which is
            # what the guard is for; this only picks the wording.
            raise InvalidSourceId(
                f"That's a {LABEL[source]} {entity} page, not an artist page."
                if entity in _KNOWN_ENTITIES else
                f"That doesn't look like a {LABEL[source]} artist page.")
        artist_id = _artist_id_from(source, segment)
        if artist_id is None:
            raise InvalidSourceId(
                f"That {LABEL[source]} link carries no usable artist id.")
        return SourceRef(source, artist_id)
    return None


def parse_artist_query(query: Optional[str]) -> Optional[SourceRef]:
    """A source reference, or None when the query is a name.

    Raises `InvalidSourceId` when the query states a source — by prefix or by
    host — and the id beside it is unusable. That is deliberately not a
    fallback to a name search: sending the literal string "discogs:abc" to
    Discogs' search API and rendering whatever comes back is a worse answer
    than a refusal.
    """
    query = (query or "").strip()
    if not query:
        return None

    from_url = _parse_url(query)
    if from_url is not None:
        return from_url

    prefix_match = _PREFIX_RE.match(query)
    if prefix_match and prefix_match.group(1).lower() in _PREFIXES:
        source = _PREFIXES[prefix_match.group(1).lower()]
        payload = prefix_match.group(2).strip()
        artist_id = _artist_id_from(source, payload)
        if artist_id is None:
            raise InvalidSourceId(
                f"{payload!r} isn't a valid {LABEL[source]} artist id."
                if payload else
                f"That's a {LABEL[source]} prefix with no id after it.")
        return SourceRef(source, artist_id)

    if sourcelookup.MB_UUID_RE.match(query):
        return SourceRef(MUSICBRAINZ, query.lower())

    return None


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------

#: Dispatch by source. The numeric sources take an int, which is how
#: `sourcelookup` declares them and where the coercion belongs.
#:
#: The lambda indirection is deliberate and must not be "simplified" to a bare
#: `sourcelookup.musicbrainz_artist` reference: binding the function at import
#: time would make a `patch.object` on the module invisible to this dict.
_LOOKUPS = {
    MUSICBRAINZ: lambda sources, sid: sourcelookup.musicbrainz_artist(
        sources, sid),
    DISCOGS: lambda sources, sid: sourcelookup.discogs_artist(
        sources, int(sid)),
    DEEZER: lambda sources, sid: sourcelookup.deezer_artist(sources, int(sid)),
}


def lookup_artist(sources, ref: SourceRef) -> Optional[dict]:
    """The one artist a ref names, shaped as a result row, or None.

    Propagates `SourceUnavailable` rather than reading an outage as a miss —
    that distinction is the whole reason `sourcelookup` uses `get_strict`, and
    the endpoint renders the two differently because telling an operator their
    id is wrong when the source is merely down sends them hunting for a
    problem that isn't there.

    The row's id is the one in the RESPONSE, not the one that was typed: a
    source answering an alias or a merged record normalises itself into the
    Add form.
    """
    found = _LOOKUPS[ref.source](sources, ref.source_artist_id)
    if not found:
        return None
    return {
        "source": ref.source,
        "source_artist_id": str(found["id"]),
        "name": found["name"],
        "thumb": found.get("thumb"),
        "detail_parts": found.get("detail_parts") or [],
    }
