"""collectionscan.py - deciding what the collection means, server-side.

The half of the old `seekr scan` that needs the database rather than the files.
It takes `collectioninv.ArtistInventory` objects from whichever storage backend
is configured — it never learns which — and decides: is this folder a bucket,
which artist is it, which album row does each directory match, and what should
be marked owned.

It imports `matching.py` DIRECTLY. That is the point of the whole exercise. The
CLI hand-copied ten of its functions; measured 2026-09-09, those copies actually
AGREE with the originals (nine AST-identical, the tenth differing only in a type
variable name). The problem was never that they disagreed -- it is that nothing
enforced the agreement. Two green test suites each validated their own copy,
nothing compared them, and one edit on either side would have broken it in
silence. Deleting a copy is the only thing that removes that question.

It calls `db` writers in-process rather than POSTing to the server it is part
of. The endpoints stay for external callers; the scan simply stops taking the
HTTP hop the CLI was forced into — and with that hop go the timeout recovery,
the cross-reference caches and the 409-idempotency dance that existed only to
survive it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

import collectioninv
from matching import (
    _name_matches_credit,
    _search_exactness_holds,
    find_matching_album,
    normalize_title,
)

log = logging.getLogger("seekr.collectionscan")

#: How an album directory came to be bound to a row, in the order the tiers are
#: tried. These names are a published contract: P6's differential compares them
#: against the CLI's own stat names (albums_matched_via_tag_id / _title /
#: _xref_bridge / _global_id), so a tier answering under another tier's name
#: would read as agreement when it is not.
#:
#: The order is load-bearing. An id beats a title because a release stored under
#: a different title from its folder — regional, edition, reissue, alternate —
#: is exactly what the id tier exists to catch, and the title tier would either
#: miss it or bind it to the wrong row.
TIERS = ("tag_id", "title", "xref_bridge", "global_id")

#: Resolves one beets-unified TXXX:MusicBrainz Album Id to the canonical key it
#: names, e.g. {"deezer_album_id": 4242}. Injected rather than reached for,
#: because it costs a rate-limited upstream call: a dry run that must make none
#: passes None, and a fully-tagged collection never pays for it at all.
TagIdResolver = Callable[[str, str], Optional[dict]]


def match_album(
    obs: "collectioninv.AlbumObservation",
    candidates: list,
    *,
    resolve_tag_id: Optional[TagIdResolver] = None,
) -> Optional[tuple]:
    """Match one album directory against one artist's album rows.

    Returns ``(row, tier)`` or ``None``. Covers the two artist-scoped tiers
    that need no upstream call by themselves — ``tag_id`` and ``title``. The
    other two in :data:`TIERS` need IO and a wider search than one artist's
    discography, so they live with the caller that owns that IO.

    The album ids arrive already parsed on the observation. The CLI re-opened
    the sample file here to read them (`seekr:2183`), which is why a scan
    parsed the same file more than once per album.
    """
    if not candidates:
        return None

    # --- tier 1a: direct release-group match -------------------------------
    # beets writes TXXX:MusicBrainz Release Group Id for MB-sourced imports and
    # it maps 1:1 to seekr's mb_release_group_id column, with no API call.
    #
    # NOT a tier, and do not re-add it: matching a NUMERIC rgid (which is a
    # Discogs MASTER id) against albums.discogs_master_id was built and
    # measured. Over the 1,139 such albums it produced 4 new bindings, none of
    # them unowned, against 132 that disagreed with the title tier — and the
    # disagreements were largely wrong ("Fugees Or Not" -> "Ready Or Not").
    # A Discogs master groups releases too loosely to be a release identity,
    # so binding on it buys nothing and risks a silent wrong `owned`.
    if obs.mb_release_group_ids:
        rg_set = set(obs.mb_release_group_ids)
        for candidate in candidates:
            cid = candidate.get("mb_release_group_id")
            if cid and cid in rg_set:
                return candidate, "tag_id"

    # --- tier 1b: the beets-unified album id -------------------------------
    # One field that may hold an MB release UUID, a Discogs release id or a
    # Deezer album id. Reached only when 1a found nothing, because resolving it
    # costs an upstream call.
    if resolve_tag_id is not None:
        for tag_id in obs.tag_album_ids:
            resolved = resolve_tag_id(tag_id, obs.title)
            if not resolved:
                continue
            for candidate in candidates:
                for key, value in resolved.items():
                    if candidate.get(key) == value:
                        return candidate, "tag_id"

    # --- tier 2: title and year, through the REAL matcher ------------------
    matched = find_matching_album(obs.title, obs.year, candidates)
    if matched is not None:
        return matched, "title"

    return None


# ---------------------------------------------------------------------------
# The blocklist: which folders are buckets rather than artists
# ---------------------------------------------------------------------------

def is_blocked_dir(db, artist_name: str) -> bool:
    """True for a non-artist bucket folder (compilations, various-artists,
    beets' Non-Album) that must not be resolved or matched as a single artist.

    Applied at the top of each per-folder worker, BEFORE name-binding. That
    ordering is the whole point: a "Compilations" folder that reaches
    name-binding latches onto a same-named monitored row, and every album under
    it then reads back as not in that artist's discography.

    Compared via `normalize_title`, NOT a looser fold. That is the folding the
    server stores in `artist_blocks.match_key` and in `artists.normalized_name`,
    and both sides must fold identically or a name blocked on the page would
    not be blocked by the scan -- with nothing to tell the operator why.

    **There is deliberately no built-in fallback list.** The CLI carried one
    (`_BUILTIN_BLOCK_NAMES`) because a scan could run while unable to reach the
    server, and falling back to nothing would let a bucket folder latch onto a
    real row. Server-side that cannot happen: this is a local SELECT. A
    built-in list would only be a second, stale source of truth for something
    the operator controls on a page -- and an operator who deleted every row
    meant it.
    """
    name = (artist_name or "").strip()
    if not name:
        return False
    keys, _mb_ids = db.blocked_artist_keys()
    return normalize_title(name) in keys


# ---------------------------------------------------------------------------
# Artist resolution: turning a folder into an artist row
#
# The CLI reached these through HTTP -- /sources/musicbrainz/artists/{id},
# /sources/deezer/artists/{id}, /sources/discogs/artists/{id}, /artists/search
# -- because it lived on the far side of the API. Server-side they are the
# `sources` registry, injected here rather than imported, for two reasons: the
# tests drive both this and the CLI's resolver from one fixture, and a dry run
# that must make no upstream call can pass a lookup object that refuses.
#
# Note what is NOT here, and is deleted rather than moved:
#
#   _recover_timed_out_add   -- a POST can time out; an in-process call cannot.
#   by_name/by_mb/by_discogs/by_deezer caches -- built because refetching
#                               /artists over HTTP was expensive. They are DB
#                               queries now.
#   the 409-carrying-the-id contract -- exists so an HTTP caller can reuse a
#                               row. add_and_sync_artist returns status
#                               "exists" with the id.
#   load_artist_blocks + _BUILTIN_BLOCK_NAMES -- an offline scan's fallback.
#                               There is no offline scan.
# ---------------------------------------------------------------------------


class LookupFailed(Exception):
    """An upstream lookup could not be completed.

    Distinct from a lookup that completed and found nothing, which returns
    None. The CLI drew the same line with request_failed(body) vs body is None,
    and it matters: a 404 is evidence about the id, while a transport failure
    is evidence about the network. Collapsing them makes a rate-limited hour
    look like a collection full of bad tags.
    """


class SourceLookups(Protocol):
    """The four upstream reads artist resolution needs.

    Each returns the artist body, or None when the source completed the lookup
    and holds no such artist. Each raises LookupFailed when the lookup itself
    failed.
    """

    def mb_artist(self, mb_id: str) -> Optional[dict]: ...

    def deezer_artist(self, deezer_id: int) -> Optional[dict]: ...

    def discogs_artist(self, discogs_id: int) -> Optional[dict]: ...

    def search_discogs(self, name: str) -> Optional[dict]: ...


@dataclass(slots=True)
class ResolvedArtist:
    """One resolved (or to-be-added) artist with cross-references."""
    source: str  # 'discogs' | 'musicbrainz' | 'deezer'
    source_artist_id: str
    name: str
    discogs_id: Optional[int] = None
    mb_id: Optional[str] = None
    deezer_id: Optional[int] = None
    thumb: Optional[str] = None
    # Where each id came from, per column, for add_and_sync_artist's `origins`.
    # Empty means every id here was read off the files' own tags -- a fact,
    # which the server records as 'supplied'. Only the Discogs name-search
    # fallback fills this in, because only it guesses: a name search returns
    # the most popular namesake, and stored unmarked that guess is
    # indistinguishable from an id an operator supplied.
    origins: dict = field(default_factory=dict)


def _bump(stats: Optional[dict], key: str, n: int = 1) -> None:
    if stats is not None:
        stats[key] = stats.get(key, 0) + n


def resolve_tag_id(
    db, lookups: SourceLookups, tag_id: str, dir_name: str,
    *, reasons: Optional[list] = None, stats: Optional[dict] = None,
) -> Optional[ResolvedArtist]:
    """Resolve one tag-extracted id to a ResolvedArtist.

    `reasons` is the optional reason sink: when supplied, every rejection
    appends one "<tag_id>:<reason>" entry so the caller can report WHY a folder
    fell back to a name search rather than only that it did. The vocabulary is
    closed -- va_uuid, api_failure, mb_404, name_mismatch, unknown_format --
    and a resolved id appends nothing.
    """
    def _reject(reason: str) -> None:
        if reasons is not None:
            reasons.append(f"{tag_id}:{reason}")

    cls = collectioninv.classify_id(tag_id)

    if cls == "musicbrainz":
        _keys, blocked_mb_ids = db.blocked_artist_keys()
        if tag_id in blocked_mb_ids:
            _bump(stats, "albums_skipped_various_artists")
            _reject("va_uuid")
            return None
        try:
            body = lookups.mb_artist(tag_id)
        except LookupFailed:
            _bump(stats, "tag_resolve_api_failures")
            _reject("api_failure")
            return None
        if body is None:
            _bump(stats, "tag_resolve_mb_404")
            _reject("mb_404")
            return None
        return ResolvedArtist(
            source="musicbrainz", source_artist_id=tag_id,
            name=body["name"], mb_id=tag_id,
        )

    if cls == "numeric":
        n = int(tag_id)
        # Both are asked before either is judged: the tag says only "a number",
        # so the name check is the only thing that can say which namespace was
        # meant, and it needs both answers to know whether the answer is
        # unique.
        failed = False
        try:
            deezer_body = lookups.deezer_artist(n)
        except LookupFailed:
            deezer_body, failed = None, True
        try:
            discogs_body = lookups.discogs_artist(n)
        except LookupFailed:
            discogs_body, failed = None, True

        deezer_ok = (
            deezer_body is not None
            and _name_matches_credit(deezer_body.get("name", ""), dir_name)
        )
        discogs_ok = (
            discogs_body is not None
            and _name_matches_credit(discogs_body.get("name", ""), dir_name)
        )

        if deezer_ok and not discogs_ok:
            _bump(stats, "tag_resolve_numeric_one_source")
            return ResolvedArtist(
                source="deezer", source_artist_id=str(n),
                name=deezer_body["name"], deezer_id=n,
            )
        if discogs_ok and not deezer_ok:
            _bump(stats, "tag_resolve_numeric_one_source")
            return ResolvedArtist(
                source="discogs", source_artist_id=str(n),
                name=discogs_body["name"], discogs_id=n,
            )
        if discogs_ok and deezer_ok:
            # BOTH namespaces hold an artist of this number whose name matches
            # the folder. The tag cannot say which was meant, so the Discogs
            # preference is a coin flip that happens to be deterministic --
            # exactly the guess the identity gate refuses at the other doors.
            # Counted so the size of that population stays visible.
            _bump(stats, "tag_resolve_numeric_ambiguous")
            log.warning("tag id %s matches on both Discogs and Deezer for %s; "
                        "preferring Discogs", tag_id, dir_name)
            return ResolvedArtist(
                source="discogs", source_artist_id=str(n),
                name=discogs_body["name"], discogs_id=n, deezer_id=n,
            )

        if failed:
            _bump(stats, "tag_resolve_api_failures")
            _reject("api_failure")
        else:
            _bump(stats, "tag_resolve_name_mismatch")
            _reject("name_mismatch")
        return None

    _bump(stats, "tag_resolve_unknown_format")
    _reject("unknown_format")
    return None


def resolve_from_tags(
    db, lookups: SourceLookups, tag_ids: list, dir_name: str,
    *, reasons: Optional[list] = None, stats: Optional[dict] = None,
) -> list:
    """Resolve every id in a (possibly multi-value) tag, de-duplicated.

    A collaboration folder's tags name several contributors, and each resolves
    to its own row -- which is why the caller can end up owning one directory
    under several artists.
    """
    out: list = []
    seen_keys: set = set()
    for tag_id in tag_ids:
        resolved = resolve_tag_id(
            db, lookups, tag_id, dir_name, reasons=reasons, stats=stats)
        if resolved is None:
            continue
        key = (resolved.source, resolved.source_artist_id)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        out.append(resolved)
    return out


def resolve_from_name(
    db, lookups: SourceLookups, dir_name: str,
    *, stats: Optional[dict] = None,
) -> Optional[ResolvedArtist]:
    """Fall back to a Discogs name search when no tag-based id resolved."""
    # Bucket folders are not real artists. Skipping the search outright saves a
    # rate-limited call that would at best resolve to a junk row. Mirrors the
    # blocked-id skip in resolve_tag_id, but keyed on the folder name.
    if is_blocked_dir(db, dir_name):
        _bump(stats, "albums_skipped_compilation_name")
        log.debug("skipping name-search fallback for bucket folder: %s",
                  dir_name)
        return None

    log.info("falling back to Discogs name search: %s", dir_name)
    try:
        match = lookups.search_discogs(dir_name)
    except LookupFailed:
        _bump(stats, "name_search_api_failures")
        return None
    if not match:
        _bump(stats, "name_search_no_results")
        return None

    # The guess clears the same name check every tag-derived id must clear.
    # Without it the two paths are inverted relative to their evidence: an
    # explicit id off the files refused for any name variation, while a search
    # hit backed by nothing is taken whole. Discogs answers a query no artist
    # could match with its nearest release-text hit, so the folder
    # `Captain Hook, Freedom Fighters` binds to "Sound Era" -- a wrong owner,
    # written silently, where a refusal is at least visible in the report.
    #
    # _search_exactness_holds is the second half of the gate and is NOT a
    # loosening: search_artists already applied a name test to certify a hit
    # exact. Refusing on the stricter artist_lookup_key alone discarded hits
    # the layer above had positively validated -- folder `Motorhead` ->
    # `Motörhead` -- costing every folder in an asciify_paths collection. A
    # gate must not be stricter than the test that already passed upstream.
    api_name = match.get("name", "")
    if not (_name_matches_credit(api_name, dir_name)
            or _search_exactness_holds(api_name, dir_name)):
        _bump(stats, "name_search_name_mismatch")
        log.info("refusing Discogs name-search guess %r for %s",
                 api_name, dir_name)
        return None

    discogs_id = int(match["discogs_id"])
    return ResolvedArtist(
        source="discogs", source_artist_id=str(discogs_id),
        name=match["name"], discogs_id=discogs_id, thumb=match.get("thumb"),
        # A NAME search, so this id is a guess -- the one path into the add
        # that does not arrive holding a fact. Every other resolver here reads
        # its ids off the files' own tags.
        origins={"discogs_id": "name"},
    )


def resolve_artist_identity(
    db, lookups: SourceLookups, dir_name: str, tag_ids: list,
    *, reasons: Optional[list] = None, stats: Optional[dict] = None,
) -> list:
    """The identity ladder for one artist directory: tags first, name second.

    Returns the artists this folder resolves to -- one in the common case,
    several when a collaboration folder's tags name multiple contributors, and
    none when nothing resolved.
    """
    resolved = (resolve_from_tags(db, lookups, tag_ids, dir_name,
                                  reasons=reasons, stats=stats)
                if tag_ids else [])
    if resolved:
        return resolved
    one = resolve_from_name(db, lookups, dir_name, stats=stats)
    return [one] if one is not None else []
