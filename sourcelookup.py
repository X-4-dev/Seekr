"""sourcelookup.py - the source-direct reads, in exactly one place.

Six lookups that translate an id read off a file's tags into something Seekr
stores: three artist lookups, a Discogs artist search, the MusicBrainz
release-group cross-reference bridge, and the album-id resolver behind the
scan's `tag_id` tier.

**Why this file exists.** Every one of them already lived in `main.py` as an
HTTP endpoint, because the host-side `seekr` CLI was on the far side of the
API and could reach them no other way. When the scan moved server-side it
stopped needing the HTTP hop -- but the endpoints stayed, and the work they do
is not a thin passthrough:

  * `MB_UUID_RE` guards a path interpolation;
  * Deezer answers "no such artist" with HTTP 200 and an error envelope;
  * the `_DEEZER_ALBUM_URL_RE` / `_DISCOGS_*_URL_RE` parsing is what turns a
    MusicBrainz url-rels response into the id triple the bridge compares on;
  * a Discogs artist search returns a ranked list, and choosing one from it is
    a judgement with a measured history (see :func:`search_discogs_artist`).

So the in-process caller had two options: copy that work, or share it. Copying
is precisely what the CLI deprecation existed to end -- the CLI carried ten
hand-copied matcher functions, and the problem was never that the copies
disagreed but that nothing would have noticed if they had. This module is the
one implementation; `main.py`'s endpoints and `collectionscan`'s adapter are
both callers.

**The contract, and why it is not the endpoints' old one.** Each function
returns the parsed answer, returns None when the source *answered* and holds
no such record, and raises `sources.SourceUnavailable` when the lookup itself
did not complete. That distinction is load-bearing: `collectionscan` records a
404 as evidence about an id (`mb_404`, a dead tag) and a failure as evidence
about the network (`api_failure`, retry next run), and an artist add can be
dropped on the strength of it.

The endpoints could not draw that line before -- they called the clients'
non-strict `get`, which maps 404, 500 and a read timeout all to None, so every
one of them answered 404 for an outage. Their own module comment says
"transient failures surface as 502 so the importer can retry rather than
silently misclassify"; going through `get_strict` here is what finally makes
that true.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from matching import normalize_title, strip_disambiguation
from sources.deezer import album_count_parts
from sources.discogs import primary_image
from sources.musicbrainz import (
    _DEEZER_ARTIST_URL_RE, _DISCOGS_ARTIST_URL_RE, artist_detail_parts,
)

log = logging.getLogger("seekr.sourcelookup")

#: MBIDs are UUIDs, and every one of these ids is interpolated into an
#: upstream URL path. Anything that is not a literal MBID is rejected before
#: the request is issued rather than after.
MB_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


class InvalidSourceId(ValueError):
    """The id is not well-formed for the namespace it was offered to.

    Distinct from "no such record": nothing was asked of the source, so this
    is neither evidence about the id nor about the network. `main.py` answers
    400; the scan never produces one, because `collectioninv.classify_id`
    has already sorted the tag into a namespace.
    """


def _mapping(body) -> Optional[dict]:
    """The body when it is a non-empty JSON object, else None.

    `get_strict` promises "the source answered", not "the source answered in
    the shape we expect": `resp.json()` hands back whatever parsed, and a JSON
    array -- an edge/WAF error page, an endpoint that changed shape -- is
    truthy. `if not body` therefore lets it through and the next
    `body.get(...)` raises AttributeError, which is NOT SourceUnavailable, so
    it escapes every caller's `except SourceUnavailable` and 500s the route
    instead of reading as the miss it is. Each function below already promises
    None for "not a usable record"; a body we cannot index is one.
    """
    return body if isinstance(body, dict) and body else None


def _shaped_artist(body: Optional[dict], id_key: str) -> Optional[dict]:
    """`{"id", "name"}`, or None when the body is not a usable artist.

    A body missing either half is treated as a miss rather than as data: the
    two callers both go on to compare the name against a folder, and a blank
    name matches nothing in a way that reads as a mismatch rather than as the
    malformed answer it is.
    """
    body = _mapping(body)
    if not body:
        return None
    name = body.get("name")
    sid = body.get(id_key)
    if not name or sid is None:
        return None
    return {"id": sid, "name": name}


# ---------------------------------------------------------------------------
# Artist lookups
# ---------------------------------------------------------------------------

def _with_presentation(shaped, body, *, thumb, detail_parts):
    """Add the Add page's two presentation keys to a shaped artist.

    Additive by design: `main.py`'s endpoints and `collectionscan`'s adapter
    read "id" and "name" and are blind to the rest. A miss (`shaped is None`)
    stays a miss and grows no keys — the caller's test is `if not found`,
    and a dict is truthy.

    Both keys are always present and always typed: `thumb` is a str or None,
    `detail_parts` is a list that may be empty but is never None. The template
    indexes them unconditionally.
    """
    if shaped is None:
        return None
    shaped["thumb"] = thumb(body) if thumb else None
    shaped["detail_parts"] = detail_parts(body) if detail_parts else []
    return shaped


def musicbrainz_artist(sources, mb_id: str) -> Optional[dict]:
    """The MusicBrainz artist with this MBID, or None if MB holds none.

    `thumb` is always None — MB carries no artist images — and
    `detail_parts` is what makes an MB row identifiable instead (see
    `artist_detail_parts`).
    """
    if not MB_UUID_RE.match(mb_id or ""):
        raise InvalidSourceId("Invalid MusicBrainz id")
    # MusicBrainzClient.get_strict already injects fmt=json.
    body = sources.musicbrainz.get_strict(f"/artist/{mb_id}")
    return _with_presentation(
        _shaped_artist(body, id_key="id"), body,
        thumb=None, detail_parts=artist_detail_parts,
    )


def musicbrainz_artist_links(sources, mb_id: str) -> Optional[dict]:
    """`{id, name, disambiguation, deezer_ids, discogs_ids}` for an MBID, or
    None if MB holds none.

    `id` is the MBID MusicBrainz ANSWERS with, which for a merged-away MBID is
    the artist it was merged into -- so one call says both whether two MBIDs
    are one artist and which Deezer/Discogs artists that artist's editors
    linked.

    EVERY linked id, not the first: an artist with two Discogs pages (an alias
    split, a duplicate Discogs merged later) links both, and
    `MusicBrainzClient.artist_url_rels` keeping only the first would read the
    second as a contradiction. The expressions are that module's, not a copy:
    the artist path segment must not be loosened (see their comment).
    """
    if not MB_UUID_RE.match(mb_id or ""):
        raise InvalidSourceId("Invalid MusicBrainz id")
    body = _mapping(sources.musicbrainz.get_strict(
        f"/artist/{mb_id}", params={"inc": "url-rels"}))
    if not body or not body.get("id"):
        return None
    deezer: set = set()
    discogs: set = set()
    for rel in body.get("relations") or []:
        url = ((rel or {}).get("url") or {}).get("resource") or ""
        for m in _DEEZER_ARTIST_URL_RE.finditer(url):
            deezer.add(int(m.group(1)))
        for m in _DISCOGS_ARTIST_URL_RE.finditer(url):
            discogs.add(int(m.group(1)))
    return {"id": body["id"], "name": body.get("name"),
            "disambiguation": body.get("disambiguation") or "",
            "deezer_ids": sorted(deezer), "discogs_ids": sorted(discogs)}


def deezer_artist(sources, deezer_id: int) -> Optional[dict]:
    """The Deezer artist with this id, or None if Deezer holds none."""
    body = sources.deezer.get_strict(f"/artist/{int(deezer_id)}")
    return _with_presentation(
        _shaped_artist(body, id_key="id"), body,
        thumb=lambda b: b.get("picture_small") or b.get("picture_medium"),
        detail_parts=album_count_parts,
    )


def discogs_artist(sources, discogs_id: int) -> Optional[dict]:
    """The Discogs artist with this id, or None if Discogs holds none."""
    body = sources.discogs.get_strict(f"/artists/{int(discogs_id)}")
    return _with_presentation(
        _shaped_artist(body, id_key="id"), body,
        thumb=lambda b: (primary_image(b) or {}).get("uri150"),
        detail_parts=None,
    )


def search_discogs_artist(sources, name: str) -> Optional[dict]:
    """One confident Discogs artist for a bare folder name, or None.

    This is the CLI's `search_artist`, which had no server-side counterpart at
    all after the deletion -- `matching._search_exactness_holds` is documented
    as re-running "`search_artist`'s OWN exactness test" and was left pointing
    at a function that no longer existed. Both halves of that gate are back
    here, together, which is the only arrangement in which either makes sense.

    Discogs distinguishes same-named artists with a numeric suffix ("Savage"
    vs "Savage (2)") and a collection folder carries no such suffix, so a bare
    name genuinely cannot say which one it means. The suffix is therefore
    ignored on BOTH sides -- otherwise a disambiguated artist is unfindable --
    and when that leaves more than one exact hit we refuse rather than guess.
    Preferring the suffix-free entry (always artist #1) is how the wrong
    artist gets monitored and its whole catalogue floods the wanted list.

    A name with no exact hit falls back to the top-ranked result, which is a
    guess: the caller re-tests it (`collectionscan.resolve_from_name`) and
    records `origins={"discogs_id": "name"}` so the guess is never stored
    looking like a fact.
    """
    results = _search_discogs_artists(sources, name)
    if not results:
        return None

    target = normalize_title(strip_disambiguation(name))
    exact = [
        r for r in results
        if r.get("name")
        and normalize_title(strip_disambiguation(r["name"])) == target
    ]
    if len(exact) > 1:
        log.warning(
            "ambiguous artist search for %r: %d same-named Discogs artists "
            "(%s). A bare folder name can't disambiguate — skipping. Monitor "
            "the correct one by hand, or re-tag the folder so its source id "
            "resolves it directly.",
            name, len(exact),
            ", ".join(f"{r.get('name')!r} (discogs_id={r.get('discogs_id')})"
                      for r in exact),
        )
        return None
    return exact[0] if exact else results[0]


def _search_discogs_artists(sources, name: str) -> list:
    """The raw ranked hits, strictly: [] means Discogs found nothing.

    `DiscogsClient.search_artists` cannot say that -- it returns [] for an
    outage too -- and an empty result here is read as evidence that a folder
    names nobody.
    """
    return sources.discogs.search_artists_strict(name)


# ---------------------------------------------------------------------------
# The cross-namespace bridge
#
# A folder's files carry ids from whichever source BEETS matched (overwhelmingly
# MusicBrainz), while an album row carries ids from whichever source SEEKR'S
# SYNC used -- and half of them hold no MusicBrainz release-group id at all.
# When those namespaces don't meet, neither id tier can bind the folder and the
# album is never marked owned. MusicBrainz records the links between them as URL
# relationships, so one lookup translates a release-group id into the Deezer /
# Discogs ids Seekr stores.
#
# The paths carry optional locale segments (deezer.com/en/album/123) and Discogs
# appends a title slug (master/751852-Artist-Title), so both are matched loosely
# up to the id. Discogs master and release links are captured into SEPARATE
# fields and must never be conflated: the two are different id spaces that
# overlap (master 21070 and release 21070 are unrelated records), so treating
# one as the other would bind the wrong row. Seekr stores both since m025,
# which is what makes the release link usable at all -- before that a /release/
# link had nowhere to match and was simply dropped.
# ---------------------------------------------------------------------------

_DEEZER_ALBUM_URL_RE = re.compile(
    r"deezer\.com/(?:[a-z]{2}/)?album/(\d+)", re.IGNORECASE)
_DISCOGS_MASTER_URL_RE = re.compile(
    r"discogs\.com/(?:[a-z]{2}/)?master/(\d+)", re.IGNORECASE)
_DISCOGS_RELEASE_URL_RE = re.compile(
    r"discogs\.com/(?:[a-z]{2}/)?release/(\d+)", re.IGNORECASE)


def musicbrainz_release_group_xref(sources, rg_id: str) -> Optional[dict]:
    """`{id, title, deezer_album_id, discogs_master_id, discogs_release_id}`.

    None only when MusicBrainz has no such release group. A release group that
    exists and carries no external links is a valid answer with three nulls --
    "this cannot be bridged" -- not a miss, and reporting it as one would read
    to the caller as a bad id.
    """
    if not MB_UUID_RE.match(rg_id or ""):
        raise InvalidSourceId("Invalid MusicBrainz release group id")
    body = sources.musicbrainz.get_strict(
        f"/release-group/{rg_id}", params={"inc": "url-rels"})
    body = _mapping(body)
    if not body:
        return None

    deezer_id = discogs_master = discogs_release = None
    for rel in body.get("relations") or []:
        url = ((rel or {}).get("url") or {}).get("resource") or ""
        if deezer_id is None:
            m = _DEEZER_ALBUM_URL_RE.search(url)
            if m:
                deezer_id = int(m.group(1))
        if discogs_master is None:
            m = _DISCOGS_MASTER_URL_RE.search(url)
            if m:
                discogs_master = int(m.group(1))
        if discogs_release is None:
            m = _DISCOGS_RELEASE_URL_RE.search(url)
            if m:
                discogs_release = int(m.group(1))
    return {
        "id": body.get("id") or rg_id,
        "title": body.get("title"),
        "deezer_album_id": deezer_id,
        "discogs_master_id": discogs_master,
        "discogs_release_id": discogs_release,
    }


# ---------------------------------------------------------------------------
# Album-level lookups, and the tag_id tier behind them
# ---------------------------------------------------------------------------

def musicbrainz_release(sources, release_id: str) -> Optional[dict]:
    """`{id, title, release_group_id}` for an MB RELEASE, or None.

    beets writes a release UUID, while Seekr stores release GROUPS, so the
    translation is the whole point of the call.
    """
    if not MB_UUID_RE.match(release_id or ""):
        raise InvalidSourceId("Invalid MusicBrainz release id")
    body = sources.musicbrainz.get_strict(
        f"/release/{release_id}", params={"inc": "release-groups"})
    body = _mapping(body)
    if not body:
        return None
    rg_id = (body.get("release-group") or {}).get("id")
    title = body.get("title")
    if not title or not rg_id:
        return None
    return {"id": body.get("id"), "title": title, "release_group_id": rg_id}


def discogs_release(sources, release_id: int) -> Optional[dict]:
    """`{id, title, master_id}` for a Discogs RELEASE, or None.

    `master_id` is null on a standalone release. Seekr stores masters, so the
    caller has nothing to match such a release against -- which is a real
    outcome and not a failure.
    """
    body = sources.discogs.get_strict(f"/releases/{int(release_id)}")
    body = _mapping(body)
    if not body:
        return None
    title = body.get("title")
    if not title:
        return None
    return {"id": body.get("id"), "title": title,
            "master_id": body.get("master_id") or None}


def deezer_album(sources, album_id: int) -> Optional[dict]:
    """`{id, title}` for a Deezer album, or None if Deezer holds none."""
    body = sources.deezer.get_strict(f"/album/{int(album_id)}")
    body = _mapping(body)
    if not body:
        return None
    title = body.get("title")
    if not title:
        return None
    return {"id": body.get("id"), "title": title}
