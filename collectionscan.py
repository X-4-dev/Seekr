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

import contextlib
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

import artistmerge
import collectioninv
import db as db_module
import referenceset
import sourcelookup
from storage import CollectionReadTimeout, CollectionUnavailable
from sources import SourceUnavailable
from matching import (
    _classify_no_match,
    _name_matches,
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
#: because it costs a rate-limited upstream call: a run given no source
#: registry passes None, and a fully-tagged collection never pays for it at
#: all. :func:`resolve_album_tag_id` is the implementation `run_scan` supplies.
#:
#: Named for the ALBUM throughout. `resolve_tag_id` -- no `album` -- is the
#: ARTIST resolver a few hundred lines down, and the two take the same shape of
#: argument and return the same shape of dict. Wiring one where the other
#: belongs would type-check, run, and bind albums to nothing.
AlbumTagIdResolver = Callable[[str, str], Optional[dict]]


def match_album(
    obs: "collectioninv.AlbumObservation",
    candidates: list,
    *,
    resolve_album_id: Optional[AlbumTagIdResolver] = None,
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
    if resolve_album_id is not None:
        for tag_id in obs.tag_album_ids:
            resolved = resolve_album_id(tag_id, obs.title)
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
# Tiers 3 and 4: the two that look beyond one artist's discography
# ---------------------------------------------------------------------------

def match_album_via_xref(
    obs, candidates: list, *, xref: Callable,
    stats: Optional[dict] = None,
) -> Optional[tuple]:
    """Tier 3: bridge MusicBrainz ids to Deezer/Discogs ones.

    Returns ``(row, release_group_id)`` -- the id being the one the caller
    should write back onto the row so the next scan binds on the cheap tier
    instead of paying this lookup again -- or None.

    Why this tier exists: a folder's files carry ids from whichever source
    BEETS matched, overwhelmingly MusicBrainz, while an album row carries ids
    from whichever source SEEKR'S SYNC used. Half the library's rows hold no
    MusicBrainz release-group id at all, so the cheap id tier -- which only
    ever compares like namespaces -- cannot bind them and the folder falls
    through to title matching. MusicBrainz records the links between the id
    spaces, so one lookup per release group translates between them.

    Deliberately AFTER the title tier: it is the only artist-scoped tier that
    costs an upstream call, at MusicBrainz's per-IP rate floor.
    """
    if not candidates or not obs.mb_release_group_ids:
        return None
    for rg_id in obs.mb_release_group_ids:
        # beets writes the Discogs MASTER id (or the literal "0" when a Discogs
        # release has no master) into its MusicBrainz-named release-group
        # field, so a numeric value here is not a MusicBrainz id and the
        # endpoint can only answer 400. Skip it rather than pay the round trip.
        if collectioninv.classify_id(rg_id) != "musicbrainz":
            continue
        links = xref(rg_id)
        if not links:
            continue
        # discogs_release_id is a release identity, so unlike the MASTER id it
        # is safe to bind on -- a master groups releases too loosely to be one.
        for key in ("deezer_album_id", "discogs_master_id",
                    "discogs_release_id"):
            want = links.get(key)
            if want is None:
                continue
            for candidate in candidates:
                # `is not None` matters: two rows that both lack an id must not
                # compare equal, or the first candidate with a null would bind.
                if (candidate.get(key) is not None
                        and candidate.get(key) == want):
                    _bump(stats, "albums_matched_via_xref")
                    return candidate, rg_id
    return None


def global_id_probes(obs) -> list:
    """(column, value, trusted) triples to probe for this album.

    `trusted` says whether a hit stands on the id ALONE. A MusicBrainz UUID is
    globally unique, so it does. A bare integer is not: the Discogs and Deezer
    id spaces overlap heavily, so a numeric hit has to corroborate on title.

    Costs no upstream call. The lookup IS the namespace disambiguation -- a
    numeric tag is simply tried against both integer columns, and whichever
    answers (if either) tells us what it was.
    """
    probes: list = []
    seen: set = set()

    def add(column: str, value: str, trusted: bool) -> None:
        if (column, value) not in seen:
            seen.add((column, value))
            probes.append((column, value, trusted))

    for rg_id in obs.mb_release_group_ids:
        cls = collectioninv.classify_id(rg_id)
        if cls == "musicbrainz":
            add("mb_release_group_id", rg_id, True)
        elif cls == "numeric" and int(rg_id) != 0:
            # beets writes the Discogs MASTER id here for a Discogs import,
            # and the literal "0" when that release has no master.
            add("discogs_master_id", rg_id, False)

    for tag_id in obs.tag_album_ids:
        if collectioninv.classify_id(tag_id) == "numeric" and int(tag_id) != 0:
            add("deezer_album_id", tag_id, False)
            add("discogs_master_id", tag_id, False)
            # beets writes a Discogs RELEASE id into this tag, and since m025 a
            # standalone release (no master) is stored under exactly that id.
            # Untrusted like the others: it must corroborate on title.
            add("discogs_release_id", tag_id, False)
    return probes


def match_album_via_global_id(
    obs, *, lookup: Callable, stats: Optional[dict] = None,
) -> list:
    """Tier 4: find this release ANYWHERE in the library, by id.

    Every tier above compares the folder against the discography of the one
    artist row it bound to. A release credited to several artists is filed
    under whichever the sync saw it as -- routinely not the one the folder is
    named for -- so a collaboration or multi-composer compilation reads back as
    "not in discography" while an exact id for it sits in the files' tags.

    Returns EVERY row carrying the id, because the same release is often
    duplicated across contributor rows and owning only one leaves the other
    unowned and re-wantable.

    This is an IDENTITY match, not a similarity one, which is what makes it
    safe where feeding more candidates to a title matcher was not.
    """
    # Collect first, decide once. A row can surface on several probes (a
    # numeric tag is tried against both integer columns), and it must be judged
    # on the STRONGEST evidence any of them offered rather than rejected on the
    # weakest -- and counted once either way.
    by_id: dict = {}
    for column, value, trusted in global_id_probes(obs):
        for row in lookup(column, value):
            album_id = row.get("id")
            previous = by_id.get(album_id)
            if previous is None or (trusted and not previous[1]):
                by_id[album_id] = (row, trusted)

    found: list = []
    for row, trusted in by_id.values():
        if not trusted and find_matching_album(obs.title, None, [row]) is None:
            # A numeric id that landed on an unrelated release. Refusing is the
            # right tie-break: a missed match is visible and self-correcting, a
            # wrong `owned` is silent both ways.
            _bump(stats, "albums_global_id_title_rejected")
            continue
        found.append(row)
    return found


class _Memo:
    """Memoises one lookup for the length of a scan, negatives included.

    A release group with no external links, or an id nothing in the library
    carries, is the COMMON case -- and without caching the miss it is re-asked
    once per album folder carrying that id. Those lookups are the expensive
    part of both tiers.

    A FAILURE is deliberately not cached: a 502 is about the request, not about
    the id, and the next album carrying it deserves a fresh attempt. Caching it
    would turn one bad minute into a whole scan's worth of missed bindings.

    `empty` is what a failure returns, and it is DECLARED rather than inferred.
    It used to be `None if len(key) == 1 else []`, which worked only because
    the two call sites happened to differ in arity -- a coincidence of those
    two, not a property of memoising. The third one-argument lookup to return
    a list would have got None and crashed wherever it was iterated.
    """

    def __init__(self, fetch: Callable, *, empty):
        self._fetch = fetch
        self._empty = empty
        self._cache: dict = {}
        self._lock = threading.Lock()

    def __call__(self, *key):
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        try:
            value = self._fetch(*key)
        except LookupFailed:
            return self._empty
        with self._lock:
            self._cache[key] = value
        return value

# ---------------------------------------------------------------------------
# The blocklist: which folders are buckets rather than artists
# ---------------------------------------------------------------------------

def blocklist_snapshot(db) -> tuple:
    """`(match_keys, mb_ids)`, read ONCE and passed down.

    `db.blocked_artist_keys()` documents its own contract: every caller
    resolves it once per operation, and that is not an optimisation -- it is
    what stops an operator's edit made mid-run from leaving one worker
    refusing a name another has already admitted. `sync.import_artists`
    resolves it before its worker pool for exactly that reason, and the CLI
    fetched it once per scan.

    The first server-side port lost that. It read the list inside
    `is_blocked_dir`, so a scan re-SELECTed it once per artist folder AND once
    per MusicBrainz tag id -- tens of thousands of queries on a real
    collection, from every worker at once, and each one a fresh chance to
    disagree with the last.
    """
    return db.blocked_artist_keys()


def _blocks(db, blocks: Optional[tuple]) -> tuple:
    """The supplied snapshot, or a fresh read for a caller outside a run."""
    return blocks if blocks is not None else db.blocked_artist_keys()


def is_blocked_dir(db, artist_name: str, *,
                   blocks: Optional[tuple] = None) -> bool:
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
    keys, _mb_ids = _blocks(db, blocks)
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
    """Every upstream read the scan needs, as one injectable surface.

    Each returns the body, or None when the source completed the lookup and
    holds no such record. Each raises LookupFailed when the lookup itself did
    not complete. **That line is the whole reason this protocol exists rather
    than the source clients being called directly:** a 404 is evidence about
    an id and a 502 is evidence about the network, the resolver records them
    as `mb_404` and `api_failure`, and an artist can be dropped on the
    strength of the first. Collapsing them makes a rate-limited hour look like
    a collection full of bad tags.

    Injected rather than imported so a dry run can pass an object that refuses
    -- and so the tests can drive this and the far side of the adapter from one
    fixture. :class:`_SourceLookups` is the production implementation and
    `run_scan` builds it for itself; nothing else should have to.
    """

    # --- artist identity ---------------------------------------------------

    def mb_artist(self, mb_id: str) -> Optional[dict]: ...

    def mb_artist_links(self, mb_id: str) -> Optional[dict]:
        """{id, deezer_ids, discogs_ids}: the MBID MB answers with (a
        merged-away one answers with its target) and every Deezer/Discogs
        artist its url-rels link. For the twin-merge pass."""
        ...

    def deezer_artist(self, deezer_id: int) -> Optional[dict]: ...

    def discogs_artist(self, discogs_id: int) -> Optional[dict]: ...

    def search_discogs(self, name: str) -> Optional[dict]: ...

    # --- album identity ----------------------------------------------------

    def mb_release_group_xref(self, rg_id: str) -> Optional[dict]:
        """{deezer_album_id, discogs_master_id, discogs_release_id} for a
        MusicBrainz release group, from its url-rels. None when the release
        group is unknown; a release group that exists and carries no links
        answers with three nulls, which is "cannot be bridged" and not a
        miss."""
        ...

    def mb_release(self, release_id: str) -> Optional[dict]:
        """{id, title, release_group_id} for an MB RELEASE. beets writes a
        release id and seekr stores release groups, so the translation is the
        point of the call."""
        ...

    def discogs_release(self, release_id: int) -> Optional[dict]:
        """{id, title, master_id}. master_id is None on a standalone release,
        which seekr has nothing to match against."""
        ...

    def deezer_album(self, album_id: int) -> Optional[dict]:
        """{id, title} for a Deezer album."""
        ...


class _SourceLookups:
    """:class:`SourceLookups` over the server's own source clients.

    A translation layer and nothing else. Every method is one call into
    `sourcelookup` plus one exception mapping, because the work each lookup
    actually does -- MBID validation, Deezer's HTTP-200 error envelope, the
    url-rels parsing behind the bridge, choosing one hit from a ranked Discogs
    search -- lives there and is shared with `main.py`'s endpoints. Re-doing
    any of it here would recreate exactly the hand-copied second
    implementation this whole exercise deleted.

    The mapping itself is the load-bearing half. `SourceUnavailable` means the
    source did not answer and `None` means it answered and holds nothing;
    `LookupFailed` carries the first through to the resolver, which records it
    as `api_failure` and retries next run rather than as `mb_404`, a dead tag.
    Letting an outage arrive as a miss is how a rate-limited hour comes to look
    like a collection full of bad tags -- and, on the add path, how a real
    artist gets dropped.
    """

    def __init__(self, sources_registry):
        self._sources = sources_registry

    def _call(self, fn, *args):
        try:
            return fn(self._sources, *args)
        except SourceUnavailable as exc:
            raise LookupFailed(str(exc)) from exc

    def mb_artist(self, mb_id):
        return self._call(sourcelookup.musicbrainz_artist, mb_id)

    def mb_artist_links(self, mb_id):
        return self._call(sourcelookup.musicbrainz_artist_links, mb_id)

    def deezer_artist(self, deezer_id):
        return self._call(sourcelookup.deezer_artist, deezer_id)

    def discogs_artist(self, discogs_id):
        return self._call(sourcelookup.discogs_artist, discogs_id)

    def search_discogs(self, name):
        return self._call(sourcelookup.search_discogs_artist, name)

    def mb_release_group_xref(self, rg_id):
        return self._call(sourcelookup.musicbrainz_release_group_xref, rg_id)

    def mb_release(self, release_id):
        return self._call(sourcelookup.musicbrainz_release, release_id)

    def discogs_release(self, release_id):
        return self._call(sourcelookup.discogs_release, release_id)

    def deezer_album(self, album_id):
        return self._call(sourcelookup.deezer_album, album_id)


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


class _Counters(dict):
    """A stats dict whose increments are atomic.

    A scan runs up to :data:`MAX_SCAN_WORKERS` folders at once and every worker
    bumps the same counters. `d[k] = d.get(k, 0) + 1` is a read, an add and a
    store, with a thread switch available between each pair, so concurrent
    bumps silently LOSE increments. Only five of the counters were ever taken
    under the run's lock; every tier counter, every resolver reason and every
    add outcome was bumped straight from the worker.

    That is not a cosmetic loss. The tier names are a published contract --
    P6's differential compares `albums_matched_via_*` against the CLI's own
    stat names -- so a dropped increment reads as two scans disagreeing rather
    than as the race it is, and it only appears above `workers=1`, which is
    not what a differential runs at.

    A dict subclass rather than a wrapper so `dict(sorted(stats.items()))`,
    `.get` and every existing reader keep working unchanged.
    """

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()

    def bump(self, key: str, n: int = 1) -> None:
        with self._lock:
            self[key] = self.get(key, 0) + n


def _bump(stats: Optional[dict], key: str, n: int = 1) -> None:
    """Add `n` to one counter, atomically where the sink supports it.

    Tests and the odd direct caller pass a plain dict, which is single-threaded
    by construction and needs no lock; a run passes a :class:`_Counters`.
    """
    if stats is None:
        return
    bump = getattr(stats, "bump", None)
    if bump is not None:
        bump(key, n)
        return
    stats[key] = stats.get(key, 0) + n


def resolve_tag_id(
    db, lookups: SourceLookups, tag_id: str, dir_name: str,
    *, reasons: Optional[list] = None, stats: Optional[dict] = None,
    blocks: Optional[tuple] = None,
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
        _keys, blocked_mb_ids = _blocks(db, blocks)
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
    blocks: Optional[tuple] = None,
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
            db, lookups, tag_id, dir_name, reasons=reasons, stats=stats,
            blocks=blocks)
        if resolved is None:
            continue
        key = (resolved.source, resolved.source_artist_id)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        out.append(resolved)
    return out


def resolve_album_tag_id(
    lookups: SourceLookups, tag_id: str, album_title: str,
    *, stats: Optional[dict] = None,
) -> Optional[dict]:
    """Tier 1b: resolve one beets-unified album id to the key seekr stores.

    Returns a single-key dict -- {"mb_release_group_id": ...},
    {"discogs_master_id": ...}, {"discogs_release_id": ...} (a standalone
    Discogs release, which has no master) or {"deezer_album_id": ...} -- or
    None.

    The mirror of :func:`resolve_tag_id` at album level, and it draws its
    namespace line the same way with one deliberate difference. When the id
    resolves in exactly ONE namespace it is unambiguous and taken WITHOUT a
    title check: that is what lets a release stored under a different title
    from the folder still bind by id, which is the entire reason an id tier
    beats the title tier. The title is consulted only to break the tie when
    the integer happens to be a valid id in BOTH spaces -- and if even that
    cannot separate them, it declines rather than guess.

    An artist id is judged the other way round (a name check on both answers)
    because a wrong artist mis-files a whole folder, while a wrong album id
    mis-owns one release. Both refuse when they cannot tell.
    """
    cls = collectioninv.classify_id(tag_id)

    if cls == "musicbrainz":
        try:
            body = lookups.mb_release(tag_id)
        except LookupFailed:
            _bump(stats, "album_tag_resolve_api_failures")
            return None
        if body is None:
            _bump(stats, "album_tag_resolve_mb_404")
            return None
        rg_id = body.get("release_group_id")
        return {"mb_release_group_id": rg_id} if rg_id else None

    if cls == "numeric":
        n = int(tag_id)
        # Both spaces are asked before either is judged, for the same reason
        # the artist resolver asks both: the tag says only "a number", so the
        # only thing that can say which space was meant is whether the OTHER
        # one also answered.
        failed = False
        try:
            deezer_body = lookups.deezer_album(n)
        except LookupFailed:
            deezer_body, failed = None, True
        try:
            discogs_body = lookups.discogs_release(n)
        except LookupFailed:
            discogs_body, failed = None, True

        def _discogs_key() -> Optional[dict]:
            master_id = (discogs_body or {}).get("master_id")
            if not master_id:
                # A standalone Discogs release. This used to return None on
                # the premise "seekr stores masters, so there is nothing to
                # match against" -- true in May, false since m025 (August),
                # which stores discogs_release_id precisely because a
                # standalone release has no master. So its exact id is bound on
                # the release column, never the master one: the two id spaces
                # overlap and name unrelated records.
                _bump(stats, "album_tag_resolve_discogs_standalone")
                return {"discogs_release_id": n}
            return {"discogs_master_id": int(master_id)}

        if deezer_body is not None and discogs_body is not None:
            deezer_t = _name_matches(deezer_body.get("title", ""), album_title)
            discogs_t = _name_matches(discogs_body.get("title", ""),
                                      album_title)
            if discogs_t and not deezer_t:
                return _discogs_key()
            if deezer_t and not discogs_t:
                return {"deezer_album_id": int(deezer_body["id"])}
            if deezer_t and discogs_t:
                _bump(stats, "album_tag_resolve_numeric_ambiguous")
                log.warning(
                    "album tag id %s matches on both Discogs and Deezer for "
                    "%r; preferring Discogs", tag_id, album_title)
                return (_discogs_key()
                        or {"deezer_album_id": int(deezer_body["id"])})
            # Both exist, neither title matches: genuinely ambiguous.
        elif discogs_body is not None:
            return _discogs_key()
        elif deezer_body is not None:
            return {"deezer_album_id": int(deezer_body["id"])}

        if failed:
            _bump(stats, "album_tag_resolve_api_failures")
        else:
            _bump(stats, "album_tag_resolve_title_mismatch")
        return None

    _bump(stats, "album_tag_resolve_unknown_format")
    return None


def resolve_from_name(
    db, lookups: SourceLookups, dir_name: str,
    *, stats: Optional[dict] = None, blocks: Optional[tuple] = None,
) -> Optional[ResolvedArtist]:
    """Fall back to a Discogs name search when no tag-based id resolved."""
    # Bucket folders are not real artists. Skipping the search outright saves a
    # rate-limited call that would at best resolve to a junk row. Mirrors the
    # blocked-id skip in resolve_tag_id, but keyed on the folder name.
    if is_blocked_dir(db, dir_name, blocks=blocks):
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
    blocks: Optional[tuple] = None,
) -> list:
    """The identity ladder for one artist directory: tags first, name second.

    Returns the artists this folder resolves to -- one in the common case,
    several when a collaboration folder's tags name multiple contributors, and
    none when nothing resolved.
    """
    resolved = (resolve_from_tags(db, lookups, tag_ids, dir_name,
                                  reasons=reasons, stats=stats, blocks=blocks)
                if tag_ids else [])
    if resolved:
        return resolved
    one = resolve_from_name(db, lookups, dir_name, stats=stats, blocks=blocks)
    return [one] if one is not None else []


# ---------------------------------------------------------------------------
# The run: one pass over the collection
# ---------------------------------------------------------------------------

#: Result-panel caps, mirroring sync.py's. Lists are sorted BEFORE truncation,
#: so what survives is the head of a stable order rather than whatever the
#: threads happened to append first.
MAX_RESULT_NAMES = 1000
MAX_RESULT_DETAILS = 50

#: Ceiling on scan concurrency. The scan resolves artists through the same
#: source clients -- and the same proxy rotator -- the sync uses, so this
#: bounds how hard one operation may lean on a shared, rate-limited pool. It
#: is not a machine-capacity number.
MAX_SCAN_WORKERS = 32


class ScanRun:
    """The single owner of "a scan is running", and of the last run's outcome.

    `POST /scan` and `/ui/scan` are PARALLEL consumers of one runner, not
    layers, and each used to hold its own lock -- `main._scan_lock` and the
    `_ImportPanel` behind the page. Two locks are two scans: both write
    ownership, manifests, genres and signatures for overlapping album ids, and
    each records a signature cache reflecting work the other partly did, which
    is the very "signatures for folders this run did not look at" failure the
    incremental design takes care to avoid. Neither surface could see the
    other's state either, so a scan started from the API showed nothing on the
    page.

    `state` is REPLACED wholesale, never mutated, so a poll can never observe
    a half-updated snapshot. The shape is the union both surfaces render:
    `summary`, `error`, `progress`, plus whatever a panel adds.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.state: dict = {"summary": None, "error": None, "progress": None}
        #: Set by either surface to ask the run to stop at the next folder
        #: boundary. An Event rather than a bool because the workers read it
        #: and the request arrives on a request thread.
        self.cancelled = threading.Event()

    @property
    def running(self) -> bool:
        return self.lock.locked()

    def begin(self) -> bool:
        """Claim the run. False when one is already in flight."""
        if not self.lock.acquire(blocking=False):
            return False
        # Cleared on the way IN, not on the way out: a cancel that lands in the
        # gap between a run finishing and the next one starting would otherwise
        # stop a run the operator never saw.
        self.cancelled.clear()
        return True

    def request_cancel(self) -> bool:
        """Ask the running scan to stop. False when nothing is running.

        There is no way to abandon a folder mid-flight, and there should not
        be: the stop lands at a folder boundary, so what has been written is a
        prefix of what a full run would write. That is safe by the same
        property that makes a crashed run safe -- ownership only ever goes one
        way, and only directories that actually matched get a signature.
        """
        if not self.running:
            return False
        self.cancelled.set()
        return True

    def release(self) -> None:
        """Give it back. Tolerates an unheld lock: the background job releases
        in a `finally`, and a run that failed before it ever claimed one must
        not turn that into a second failure on the way out."""
        try:
            self.lock.release()
        except RuntimeError:
            pass


#: The process-wide scan. Module-level for the same reason the importer panels
#: are: only the two scan surfaces touch it, so keeping it here means a status
#: route can never 500 because app.state was populated by a different version.
SCAN_RUN = ScanRun()


#: How long the scan keeps retrying an unreachable collection agent before
#: treating it as gone. A scan is a background job measured in hours, so it
#: can afford to wait out an agent restart, a tailnet reconnect or a brief
#: network partition -- losing the run to one of those costs far more than
#: the wait does (see scan-cancel semantics: a lost run also loses its whole
#: signature pass).
AGENT_RETRY_BUDGET_S = 300.0

#: Seconds to wait before each successive retry; the last value repeats. The
#: cap matters more than the shape: an agent that is coming back does so
#: within a poll or two, and one that is not should be probed sparsely rather
#: than hammered by every worker at once.
#:
#: These are NOT the intervals between attempts. Each failed call costs ~5-6s
#: of its own first, because storage._get_session already retries connects
#: twice with its own backoff before raising. Measured against a stopped agent
#: in the test environment 2026-09-11: the early attempts landed 7s, 7s and 9s
#: apart while this tuple said 1, 2, 4, and the budget bought 13 attempts over
#: 305s rather than the ~14 the unit tests' instant calls imply. So the early
#: backoff is a minority of the real interval. The budget is wall-clock
#: either way, which is the only thing it promises.
_AGENT_RETRY_BACKOFF = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)

#: Granularity at which a backoff checks for cancellation. Small enough that
#: Cancel feels immediate, large enough not to spin.
_AGENT_RETRY_TICK = 0.5


def _wait_unless_stopped(
    seconds: float,
    should_stop: Optional[Callable[[], bool]],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> bool:
    """Sleep `seconds`, returning False as soon as `should_stop()` is true.

    Sliced rather than one sleep() call because the backoff reaches 30s: an
    operator who has pressed Cancel would otherwise watch a spinner for up to
    half a minute, which is indistinguishable from a hung scan.
    """
    deadline = clock() + seconds
    while True:
        if should_stop is not None and should_stop():
            return False
        remaining = deadline - clock()
        if remaining <= 0:
            return True
        sleep(min(_AGENT_RETRY_TICK, remaining))


def _with_agent_retry(
    call: Callable,
    *,
    what: str,
    should_stop: Optional[Callable[[], bool]] = None,
    budget: Optional[float] = None,
    sleep: Optional[Callable[[float], None]] = None,
    clock: Optional[Callable[[], float]] = None,
):
    """Run `call`, retrying while the collection is merely UNREACHABLE.

    Retries CollectionUnavailable only. A plain OSError -- a refused API key,
    a 404, an inventory-version mismatch between two separately-deployed
    containers -- is re-raised on the first attempt: it will answer the same
    way on the fiftieth, and the scan would otherwise pay the whole budget
    for that answer once per artist folder.

    Gives up once `budget` has elapsed, or as soon as `should_stop()` is true,
    re-raising the last failure either way. Callers distinguish the two by
    asking should_stop() themselves -- a run that is stopping was not let down
    by the agent.

    `sleep` and `clock` are injected so the schedule can be tested without
    one, not because anything else should pass them. They and `budget`
    resolve their defaults HERE rather than in the signature, so the module
    constants stay patchable — a default argument binds once at import and
    would ignore any later change to AGENT_RETRY_BUDGET_S.
    """
    budget = AGENT_RETRY_BUDGET_S if budget is None else budget
    sleep = sleep or time.sleep
    clock = clock or time.monotonic

    started = clock()
    attempt = 0
    while True:
        try:
            result = call()
        except CollectionUnavailable as exc:
            elapsed = clock() - started
            if elapsed >= budget:
                log.error(
                    "%s: collection agent still unreachable after %.0fs, "
                    "giving up (%d attempts): %s",
                    what, elapsed, attempt + 1, exc,
                )
                raise
            wait = _AGENT_RETRY_BACKOFF[
                min(attempt, len(_AGENT_RETRY_BACKOFF) - 1)
            ]
            log.warning(
                "%s: collection agent unreachable (%s); retrying in %.0fs "
                "[attempt %d, %.0fs of %.0fs budget used]",
                what, exc, wait, attempt + 1, elapsed, budget,
            )
            if not _wait_unless_stopped(wait, should_stop, sleep, clock):
                raise
            attempt += 1
            continue
        if attempt:
            log.info("%s: collection agent answered again after %d retr%s",
                     what, attempt, "y" if attempt == 1 else "ies")
        return result


class ScanAborted(OSError):
    """The collection could not be read, so the run stopped without writing.

    An OSError subclass because that is what the storage backend raises and
    what the caller already has to handle; a distinct type so the surfaces can
    say "the collection is unreachable" rather than "something failed".
    """


def hold_as_local(db, inv, *, dry_run: bool = False) -> Optional[int]:
    """Hold a bucket folder as a local placeholder carrying its albums.

    A blocked folder used to be skipped outright, which left its albums with
    nowhere to live. One call does the whole folder -- ensure the row, upsert
    the albums, store their paths, push their manifests and genres -- because
    the alternative is a generic "create an album from nothing" primitive,
    which nothing in this system should have.

    This is the body POST /artists/local exposes; the endpoint and the scan
    call the same function so there is one implementation of it.
    """
    if dry_run:
        log.info("[DRY] would hold %s as a local placeholder (%d albums)",
                 inv.name, len(inv.albums))
        return None

    artist_id, _created = db.add_local_artist(inv.name)
    rows = db.upsert_local_albums(artist_id, [
        {"title": a.title, "year": a.year, "path": a.reldir,
         "release_type": None}
        for a in inv.albums
    ])
    by_title = {r["title"]: r["id"] for r in rows}

    manifests = [
        (by_title[a.title.strip()], list(a.files))
        for a in inv.albums
        if a.files and a.title.strip() in by_title
    ]
    if manifests:
        db.set_album_files_bulk(manifests)
    tags = [
        (by_title[a.title.strip()], list(a.track_tags))
        for a in inv.albums
        if a.track_tags and a.title.strip() in by_title
    ]
    if tags:
        db.set_album_track_tags_bulk(tags)
    genres = [
        (by_title[a.title.strip()], a.genres)
        for a in inv.albums
        if a.genres and a.title.strip() in by_title
    ]
    if genres:
        db.set_album_genres_bulk(genres)
    return artist_id



def _rows_named_by_tag(rows: list, tag_id: str) -> list:
    """Which of `rows` a raw artist tag id points at, across every namespace.

    NO name check is applied, because the only caller intersects the result
    with rows that already share the folder's exact name -- so a numeric id
    colliding across the Discogs and Deezer spaces can never drag a folder
    onto an unrelated artist. At worst it picks the wrong one of two
    identically-named rows, which is what refusing leaves to a name search.
    """
    cls = collectioninv.classify_id(tag_id)
    if cls == "musicbrainz":
        return [r for r in rows if r.get("mb_id") == tag_id]
    if cls == "numeric":
        n = int(tag_id)
        return [r for r in rows
                if r.get("discogs_id") == n or r.get("deezer_id") == n]
    return []


def _artist_ids_by_name(db, name: str, tag_ids=(), *,
                        stats: Optional[dict] = None) -> list:
    """The ids of :func:`_name_bound_rows`. See it for the rules."""
    return [row["id"] for row in
            _name_bound_rows(db, name, tag_ids, stats=stats)]


def _name_bound_rows(db, name: str, tag_ids=(), *,
                     stats: Optional[dict] = None,
                     twins: Optional[list] = None) -> list:
    """Artist rows a folder name already names.

    One row: that row. Several: the folder's own FILES decide, and only if
    they can.

    MusicBrainz genuinely holds distinct artists of one name, and the discovery
    importers mint a bare-MB twin beside an established row, so a real library
    has hundreds of such collisions. The failure this guards against is a
    folder latching onto the wrong one -- every album under it then reads back
    as not in that artist's discography, and nothing downstream can tell that
    from a correct bind.

    But refusing outright, which is what the first server-side port did, throws
    away the case the CLI actually solved. The files carry the artist id beets
    matched; intersecting it against the same-named rows is EVIDENCE, not a
    pick, it costs no upstream call, and in a real library it names the correct
    row for essentially every such folder. Rows outside the same-named set are
    never eligible, which bounds a wrong tag to picking a wrong twin rather
    than an unrelated artist.

    **With no usable tag it still refuses** -- and here it deliberately parts
    company with the CLI, which returned the whole same-named set and searched
    all of them. Server-side the caller has somewhere better to fall: the
    identity ladder resolves the folder through Discogs and looks the answer up
    by CROSS-REFERENCE, which lands on whichever row actually carries that id.
    That is a narrower and better-evidenced answer than owning albums under
    every twin.

    When the tags name exactly ONE row, `(name, survivor_id, other_ids,
    by_mbid)` is
    appended to `twins` for :func:`_merge_same_named_twins` to consider after
    the walk. Only considered, never decided here: the tags prove which row
    the folder means, not that the other rows are the same artist.
    """
    rows = db.artists_by_normalized_name(normalize_title(name))
    if len(rows) < 2:
        return rows

    named: list = []
    seen: set = set()
    for tag_id in tag_ids:
        for hit in _rows_named_by_tag(rows, tag_id):
            if hit["id"] not in seen:
                seen.add(hit["id"])
                named.append(hit)
    if named:
        _bump(stats, "artists_same_named_narrowed_by_tag")
        log.info("artist dir %r is held by %d rows (%s); its files' tags name "
                 "%s", name, len(rows),
                 ", ".join(str(r["id"]) for r in rows),
                 ", ".join(str(r["id"]) for r in named))
        if twins is not None and len(named) == 1:
            by_mbid = any(
                collectioninv.classify_id(t) == "musicbrainz"
                and named[0] in _rows_named_by_tag(rows, t)
                for t in tag_ids)
            twins.append((name, named[0]["id"], tuple(
                r["id"] for r in rows if r["id"] != named[0]["id"]),
                by_mbid))
        return named

    _bump(stats, "artists_same_named_ambiguous")
    log.warning(
        "artist dir %r is held by %d rows (%s) and its files carry no tag "
        "naming any of them — falling back to the identity ladder. Re-tag the "
        "folder so its artist id resolves, or merge the duplicate rows.",
        name, len(rows), ", ".join(str(r["id"]) for r in rows))
    return []


def _existing_artist_ids(db, resolved_list: list) -> list:
    """Local artist ids for identities already in the database.

    This is the whole of what the CLI's four cross-reference caches did. They
    existed because refetching /artists over HTTP was expensive; here it is an
    indexed lookup, so there is nothing to cache and nothing to invalidate.
    """
    ids: list = []
    for resolved in resolved_list:
        try:
            row = db.find_artist_by_any_cross_ref(
                discogs_id=resolved.discogs_id,
                mb_id=resolved.mb_id,
                deezer_id=resolved.deezer_id,
            )
        except ValueError:
            # Conflicting cross-refs point at different existing rows. That is
            # a real data problem and not something a scan should adjudicate:
            # leave the folder unbound and let the report carry it.
            log.warning("conflicting cross-references for %s; leaving the "
                        "folder unbound", resolved.name)
            continue
        if row is not None and row.get("id") not in ids:
            ids.append(row["id"])
    return ids


def _merge_same_named_twins(db, twins: list, *,
                            lookups: Optional["SourceLookups"] = None,
                            guard: Optional[Callable] = None,
                            blocks: Optional[tuple] = None,
                            stats: Optional[dict] = None,
                            dry_run: bool = False,
                            outcomes: Optional[list] = None) -> None:
    """Merge the same-named rows a folder's tags did NOT name into the one
    they did. Runs once, after the walk.

    `twins` is what :func:`_name_bound_rows` recorded: `(name, survivor_id,
    other_ids, by_mbid)` per folder whose files named exactly one of several
    rows.

    That evidence proves which row the FOLDER belongs to. It does not prove
    the other rows are the same artist -- MusicBrainz holds many distinct acts
    per name -- so a twin is merged only on identity evidence:

    - nothing it carries contradicts the survivor: in every cross-ref column,
      anchor included, at least one of the two is empty -- except two MBIDs
      MusicBrainz ITSELF resolves to one artist (a merged-away duplicate
      answers with its target);
    - and every Deezer/Discogs id the twin would hand over is one the
      survivor's MusicBrainz artist LINKS to. "No conflict" alone is not
      evidence when the two rows simply hold ids in different namespaces:
      measured on the 2026-09-23 production copy, 3 of 62 such merges were
      contradicted by MB's own links (Klima, Zoé, OGUZ) and 5 had no link to
      check. A contradicted or unlinked id refuses.

    Anything else is a namesake until an operator says otherwise, and is left
    for the merge page. Further refusals, all in the conservative direction:

    - the name, or an MBID either row holds (or MB proves), is on the artist
      blocklist. The scan never name-binds a blocked folder, so this is a
      second line; without it a bucket placeholder could fold into a real
      row, or a merge could quietly make the survivor a blocked artist;
    - the folder's tags named the survivor only by a NUMERIC id. A bare number
      could be a Discogs or a Deezer id (see `_rows_named_by_tag`), and a
      coincidence across those two spaces is harmless when all it does is pick
      a binding, but not when it deletes a row;
    - two folders of one folded name named different rows: the library holds
      both artists;
    - the merge would WIDEN the survivor's monitoring. merge_artists keeps the
      most permissive mode of the rows it joins, and an unattended flip from
      'selected' to 'all' would queue the survivor's whole discography.

    Each twin is checked against the survivor AS IT NOW IS, so an id one twin
    just handed over refuses a second twin carrying a different one.

    MusicBrainz is asked BEFORE `guard` is entered, because `guard` holds the
    artist-sync locks and a lookup costs a rate-limited second or two. The
    merges themselves run under it, serially, after the walk: workers bind
    folders concurrently, and a sync writing albums to a row being deleted is
    the race those locks exist to exclude. When `guard` cannot take them this
    run merges nothing and the pairs are met again by the next scan.

    `outcomes` collects `(kind, name, text)` per considered twin for the
    scan's summary: an unattended, irreversible action has to be reviewable
    somewhere other than a log that rotates.
    """
    def note(kind: str, name: str, text: str) -> None:
        if outcomes is not None:
            outcomes.append((kind, name, text))

    if not twins:
        return
    blocked_keys, blocked_mbids = _blocks(db, blocks)

    by_name: dict = {}
    for name, survivor_id, others, by_mbid in twins:
        by_name.setdefault(normalize_title(name), []).append(
            (name, survivor_id, others, by_mbid))

    pairs: list = []
    for norm, entries in sorted(by_name.items()):
        name = entries[0][0]
        survivors = sorted({e[1] for e in entries})
        victim_ids = sorted(
            {v for e in entries for v in e[2]} - set(survivors))
        if norm in blocked_keys:
            _bump(stats, "artists_auto_merge_refused_blocked",
                  len(victim_ids))
            text = "kept apart: the name is on the artist blocklist"
            log.info("not merging same-named rows for %r: %s", name, text)
            note("refused", name, text)
            continue
        if len(survivors) > 1:
            # Two folders of this name, tagged for two different rows: the
            # library holds both artists, so neither row is a duplicate.
            _bump(stats, "artists_auto_merge_refused_disagreeing_folders")
            text = ("kept apart: its folders' tags name different rows ("
                    + ", ".join(str(s) for s in survivors) + ")")
            log.warning("not merging same-named rows for %r: %s", name, text)
            note("refused", name, text)
            continue
        survivor_id = survivors[0]
        if not any(e[3] for e in entries):
            _bump(stats, "artists_auto_merge_refused_numeric_tag_only",
                  len(victim_ids))
            text = (f"kept {', '.join(map(str, victim_ids))} apart from "
                    f"{survivor_id}: only a numeric tag id named {survivor_id}, "
                    "which could be a Discogs or a Deezer id")
            log.info("not merging same-named rows for %r: %s", name, text)
            note("refused", name, text)
            continue
        pairs.extend((norm, name, survivor_id, v) for v in victim_ids)

    if not pairs:
        return

    evidence = _mb_evidence(db, pairs, lookups, stats=stats)

    with (guard() if guard is not None else contextlib.nullcontext(True)) \
            as held:
        if not held:
            _bump(stats, "artists_auto_merge_skipped_sync_running", len(pairs))
            log.warning(
                "not merging %d same-named artist row(s): an artist sync is "
                "running, and merging under it could delete a row the sync "
                "is writing to. The next scan will try again.", len(pairs))
            for _norm, name, survivor_id, victim_id in pairs:
                note("refused", name,
                     f"{victim_id} into {survivor_id} not tried: an artist "
                     "sync was running")
            return
        for norm, name, survivor_id, victim_id in pairs:
            _merge_one_twin(db, norm, name, survivor_id, victim_id,
                            evidence=evidence, blocked_mbids=blocked_mbids,
                            stats=stats, dry_run=dry_run, note=note)


#: The Deezer/Discogs cross-ref columns, and the key each one's linked ids
#: come back under from `mb_artist_links`.
_FOREIGN_LINK_KEYS = {"deezer_id": "deezer_ids", "discogs_id": "discogs_ids"}


def _effective_ids(row: dict) -> dict:
    """A row's id per cross-ref column, counting its ANCHOR, as strings.

    `source_artist_id` is an id in its source's namespace even where the
    matching column is empty -- migration 002 cleared the column on rows that
    raced each other and left the anchor. Reading the columns alone would let
    a row anchored on a different artist pass as one carrying no id at all.
    Strings, because the anchor is TEXT and the Deezer/Discogs columns are
    INTEGER, and an id is only compared for equality.
    """
    ids = {col: row.get(col) for col in artistmerge.XREF_COLUMNS}
    anchor_col = artistmerge.ANCHOR_COLUMN.get(row.get("source") or "")
    if anchor_col and ids[anchor_col] is None and row.get("source_artist_id"):
        ids[anchor_col] = row["source_artist_id"]
    return {col: None if v is None else str(v) for col, v in ids.items()}


def _mb_conflict(survivor: dict, victim: dict) -> Optional[tuple]:
    """The two MBIDs, when that is a pair's ONLY conflicting column."""
    s_ids, v_ids = _effective_ids(survivor), _effective_ids(victim)
    conflicts = [col for col in artistmerge.XREF_COLUMNS
                 if s_ids[col] and v_ids[col] and s_ids[col] != v_ids[col]]
    if conflicts == ["mb_id"]:
        return s_ids["mb_id"], v_ids["mb_id"]
    return None


def _foreign_handover(survivor: dict, victim: dict) -> dict:
    """The Deezer/Discogs ids the twin carries and the survivor lacks --
    what a merge would hand over, and so what MusicBrainz must confirm."""
    s_ids, v_ids = _effective_ids(survivor), _effective_ids(victim)
    return {col: v_ids[col] for col in _FOREIGN_LINK_KEYS
            if v_ids[col] and not s_ids[col]}


def _mb_evidence(db, pairs: list, lookups, *,
                 stats: Optional[dict]) -> dict:
    """MBID -> `mb_artist_links` answer, for every MBID a pair needs.

    A pair needs both MBIDs when they are its only conflict (does MB resolve
    them to one artist?), and the survivor's MBID when the twin would hand
    over a Deezer/Discogs id (does MB's artist link to it?). A value of None
    means MB holds no such artist, which proves nothing. A MISSING key means
    the question was not answered -- no lookups, or the source failed -- and
    the pair is refused rather than guessed.
    """
    evidence: dict = {}
    if lookups is None:
        return evidence
    failed: set = set()
    for norm, _name, survivor_id, victim_id in pairs:
        current = {r["id"]: r for r in db.artists_by_normalized_name(norm)}
        survivor, victim = current.get(survivor_id), current.get(victim_id)
        if survivor is None or victim is None:
            continue
        wanted = list(_mb_conflict(survivor, victim) or ())
        if _foreign_handover(survivor, victim):
            wanted.append(_effective_ids(survivor)["mb_id"])
        for mbid in wanted:
            if not mbid or mbid in evidence or mbid in failed:
                continue
            try:
                evidence[mbid] = lookups.mb_artist_links(mbid)
            except LookupFailed as exc:
                failed.add(mbid)
                _bump(stats, "artists_auto_merge_mb_unavailable")
                log.warning("could not ask MusicBrainz about %s: %s",
                            mbid, exc)
            except sourcelookup.InvalidSourceId:
                evidence[mbid] = None
    return evidence


def _merge_one_twin(db, norm: str, name: str, survivor_id: int,
                    victim_id: int, *, evidence: dict, blocked_mbids,
                    stats: Optional[dict], dry_run: bool,
                    note: Callable) -> None:
    """One step of :func:`_merge_same_named_twins`. See it for the rules."""
    # Re-read by name, not by id: a row renamed since the walk is no longer
    # a twin, and one deleted is nothing to merge.
    current = {r["id"]: r for r in db.artists_by_normalized_name(norm)}
    survivor, victim = current.get(survivor_id), current.get(victim_id)
    if survivor is None or victim is None:
        return

    def refuse(key: str, why: str) -> None:
        _bump(stats, key)
        text = f"kept {victim_id} apart from {survivor_id}: {why}"
        log.warning("not merging artist %d into %d (%r): %s -- merge them on "
                    "the Merge/Split page if they are one artist",
                    victim_id, survivor_id, name, why)
        note("refused", name, text)

    s_ids, v_ids = _effective_ids(survivor), _effective_ids(victim)
    conflicts = [col for col in artistmerge.XREF_COLUMNS
                 if s_ids[col] and v_ids[col] and s_ids[col] != v_ids[col]]

    mb_proof = None
    mbids = _mb_conflict(survivor, victim)
    if mbids is not None:
        answers = [evidence.get(m, _UNASKED) for m in mbids]
        if _UNASKED in answers:
            refuse("artists_auto_merge_refused_conflicting_ids",
                   f"different MBIDs ({mbids[0]} vs {mbids[1]}) and "
                   "MusicBrainz could not be asked whether they are one "
                   "artist")
            return
        canon = [(a or {}).get("id") for a in answers]
        if canon[0] is not None and canon[0] == canon[1]:
            mb_proof = canon[0]
            conflicts = []
    if conflicts:
        refuse("artists_auto_merge_refused_conflicting_ids",
               "they carry different ids ("
               + "; ".join(f"{col} {s_ids[col]} vs {v_ids[col]}"
                           for col in conflicts)
               + "), so they may be different artists of one name")
        return

    held_blocked = sorted(
        m for m in {s_ids["mb_id"], v_ids["mb_id"], mb_proof}
        if m and m in blocked_mbids)
    if held_blocked:
        refuse("artists_auto_merge_refused_blocked",
               f"MBID {', '.join(held_blocked)} is on the artist blocklist")
        return

    handover = _foreign_handover(survivor, victim)
    if handover:
        links = evidence.get(s_ids["mb_id"], _UNASKED)
        if links is _UNASKED:
            refuse("artists_auto_merge_refused_unconfirmed",
                   f"{victim_id} carries "
                   + ", ".join(f"{c} {v}" for c, v in handover.items())
                   + " and MusicBrainz could not be asked whether "
                   f"{s_ids['mb_id']} links to it")
            return
        for col, value in handover.items():
            linked = (links or {}).get(_FOREIGN_LINK_KEYS[col]) or []
            if value in {str(x) for x in linked}:
                continue
            if linked:
                why = (f"{victim_id} carries {col} {value}, but MusicBrainz "
                       f"links {s_ids['mb_id']} to "
                       + ", ".join(str(x) for x in linked)
                       + " -- a different artist")
            else:
                why = (f"{victim_id} carries {col} {value} and MusicBrainz "
                       f"has no {col.split('_')[0]} link on "
                       f"{s_ids['mb_id']} to confirm it")
            refuse("artists_auto_merge_refused_unconfirmed", why)
            return

    kept_mode = survivor.get("monitor_mode") or "none"
    merged_mode = artistmerge.merged_monitor_mode([survivor, victim])
    if merged_mode != kept_mode:
        refuse("artists_auto_merge_refused_monitor_widening",
               f"merging would widen {survivor_id}'s monitoring from "
               f"{kept_mode!r} to {merged_mode!r}")
        return

    # The survivor takes whatever ids only the twin had. merge_artists keeps
    # the survivor's value for any column not named, which here is None --
    # dropping the twin's id would lose the very cross-ref that made it.
    keep_ids = {
        col: victim[col] for col in artistmerge.XREF_COLUMNS
        if victim.get(col) is not None and survivor.get(col) is None
    }
    if mb_proof is not None and mb_proof != survivor.get("mb_id"):
        # MusicBrainz's current id for the artist, whichever row held it --
        # or neither, when both were merged away into a third.
        keep_ids["mb_id"] = mb_proof
    try:
        plan = db.merge_artists(survivor_id, [victim_id], keep_ids=keep_ids,
                                dry_run=dry_run)
    except (ValueError, RuntimeError, sqlite3.IntegrityError) as exc:
        # ValueError: an id belongs to a row outside the merge. RuntimeError:
        # albums landed under the twin after the plan. IntegrityError: a
        # writer outside the sync locks (an importer) added a colliding album
        # between the plan and the write. All roll back whole.
        _bump(stats, "artists_auto_merge_failed")
        log.warning("could not merge artist %d into %d (%r): %s",
                    victim_id, survivor_id, name, exc)
        note("refused", name,
             f"{victim_id} into {survivor_id} failed: {exc}")
        return

    how = []
    if mb_proof is not None:
        how.append("MusicBrainz resolves both MBIDs to one artist")
    if handover:
        how.append("MusicBrainz links "
                   + ", ".join(f"{c} {v}" for c, v in handover.items()))
    text = (f"{victim_id} into {survivor_id}: {len(plan['moves'])} album(s) "
            f"moved, {len(plan['collisions'])} folded"
            + (f" ({'; '.join(how)})" if how else ""))
    if dry_run:
        _bump(stats, "artists_auto_merge_dry_run")
        log.info("[DRY] would merge artist %s (%r)", text, name)
        note("dry_run", name, text)
        return
    _bump(stats, "artists_auto_merged")
    if mb_proof is not None:
        _bump(stats, "artists_auto_merged_via_mb_redirect")
    log.info("merged artist %s (%r)", text, name)
    note("merged", name, text)
    for warning in plan["warnings"]:
        log.warning("merging artist %d into %d: %s",
                    victim_id, survivor_id, warning)


#: A MusicBrainz lookup that was never answered. Distinct from None, which is
#: MusicBrainz answering that it holds no such artist.
_UNASKED = object()


def _with_track_signal(ctx: "_ScanContext", report: "_ScanReport",
                       reldir: str, inv):
    """`inv` again, this time carrying the per-track titles and durations.

    The scan's main pass reads every folder WITHOUT the track signal, because
    nothing on that pass consumes it and it is the bulk of the cost of reading
    a folder -- 87% measured on the production collection, 74% on a local SSD.
    This is the one path that DOES consume it: an artist is about to be added,
    and the titles and durations are the only evidence identity-proof stage 3
    has, so the folder is read once more, for real.

    **The overhead is exactly one lean read**, the superseded one, because the
    signature, the sample tags and the file manifest are computed a second time
    and thrown away. Its size relative to a full read is whatever the track
    signal ISN'T, so it moves with the storage: measured +0.215s (+14%) per
    added folder on the production collection, +13.3ms (+39%) on a local SSD.
    Quote it as "one lean read", never as a fixed percentage.

    That is deliberate. Avoiding it needs a second protocol method returning
    only the signal, and doubling the storage seam to save one lean read on the
    rarest path is the wrong trade -- **and the comparison that matters is not
    against the read but against the ADD**, which then resolves cross-references
    by name, creates the row and runs an initial sync of the whole discography
    against rate-limited sources. One production add measured 771s. A fifth of
    a second beside that is not the thing to optimise.

    On a library that is already largely owned this runs for a handful of
    folders in a run. A greenfield import pays it for every folder -- and is
    dominated by those same adds, so it is noise there too.

    **Narrowed to the albums `inv` already holds.** Under `--incremental` the
    caller has filtered `inv` down to the CHANGED albums, and the reference set
    is built from those on purpose: a new artist has no cached signatures, so
    all its folders are changed and the set is complete anyway, while a rebind
    on an incremental run sees fewer releases -- never wrong ones -- and the
    identity gate fails closed on thin evidence rather than open. Re-reading
    the whole folder and using all of it would quietly widen that.

    Falls back to the inventory it was given if the re-read fails. A thinner
    reference set means a weaker proof; losing the folder means no artist at
    all, and the collection was readable moments ago.

    But degrading is the FLOOR, not the first response: this read is the only
    evidence identity-proof stage 3 gets, and which artist row a folder binds
    to is decided by it. So an unreachable collection is retried like every
    other agent read, and the fallback is what happens once that budget is
    spent. The window is narrow by construction -- the lean read of the same
    folder succeeded moments ago -- which is exactly why a failure here is
    far more likely to be a blip than a dead agent.
    """
    try:
        fresh = _with_agent_retry(
            lambda: ctx.storage.inventory(
                reldir, with_track_signal=True,
                # This re-read REPLACES the main pass's inventory, so it has
                # to carry the tags too or a newly-added artist's albums
                # would be the only unindexed ones. The cache rides along
                # for the same reason it does on the main pass.
                with_track_tags=True,
                known_signatures=ctx.cached_by_dir.get(reldir)),
            what=f"track-signal re-read of {reldir}",
            should_stop=ctx.should_stop,
        )
    except OSError as exc:
        _bump(report.stats, "track_signal_reread_failed")
        log.warning("could not re-read %s for its track signal (%s); adding "
                    "with the evidence already in hand", reldir, exc)
        return inv
    # Narrowed to the albums `inv` holds, and a STUB among them keeps its
    # lean observation instead: an album that changed back to its cached
    # signature between the two reads comes back as signature-only, and a
    # stub handed to the add would be evidence of nothing.
    lean = {a.reldir: a for a in inv.albums}
    kept = []
    for a in fresh.albums:
        if a.reldir not in lean:
            continue
        if a.unchanged:
            _bump(report.stats, "track_signal_reread_stubbed")
            kept.append(lean[a.reldir])
        else:
            kept.append(a)
    _bump(report.stats, "track_signal_rereads")
    return collectioninv.ArtistInventory(
        version=fresh.version, reldir=inv.reldir, name=inv.name, albums=kept)


def _tag_identity_override(
    ctx: "_ScanContext", report: "_ScanReport", inv, bound_row, tag_ids,
) -> Optional[list]:
    """A folder bound by NAME whose files name a different MB artist.

    Returns the artist ids to rebind to, or None to keep the name binding.

    This is the CLI's `_scan_tag_identity_override`, and it guards a failure
    that is otherwise silent in both directions. Two distinct artists share a
    name; the library monitors one; a folder of the OTHER one's albums lands on
    the monitored row purely because the strings match. Every album under it
    then reads back as "not in this artist's discography", the folder is
    reported unmatched, and the correct artist is never added -- while the row
    it latched onto looks perfectly bound.

    Conservative by construction, in this order:

      * only when exactly ONE row bound. With several still in play the tags
        have already had their say in `_name_bound_rows`, and re-running this
        on an arbitrary member is the arbitrariness that narrowing removes.
      * MB UUIDs only. They are globally unique, so there is no id-namespace
        collision to mistake for a disagreement; a numeric Discogs/Deezer tag
        is deliberately ignored.
      * the bound row must carry an mb_id. Without one there is nothing to
        disagree WITH, and "the row has no MBID" is not evidence it is wrong.
      * agreement is decided IN MEMORY and costs no call, which is the
        overwhelmingly common case -- a correctly-monitored folder pays
        nothing.
      * a rebind target must SHARE THE FOLDER NAME. A beets mistag pointing at
        an unrelated artist must never drag a whole folder off its binding.

    `--tag-first` is not a substitute. It runs the ladder for every folder,
    at an upstream call each; this fires only on a genuine disagreement.
    """
    bound_mb = bound_row.get("mb_id")
    if not bound_mb:
        return None
    _keys, blocked_mb_ids = _blocks(ctx.db, ctx.blocks)
    mb_tags = [t for t in tag_ids
               if collectioninv.classify_id(t) == "musicbrainz"
               and t not in blocked_mb_ids]
    # No MB tag, or the tag agrees with the row: nothing to do, and nothing
    # asked upstream.
    if not mb_tags or bound_mb in mb_tags:
        return None

    # The disagreement is now established, and establishing it cost NOTHING --
    # it is a set comparison against ids already parsed off the observations.
    # Counted before the gate below, so the size of this population is visible
    # from a run that does not act on it. That ordering is the point: the
    # upstream cost of ACTING is one MusicBrainz lookup per disagreeing folder,
    # and nobody has ever measured how many folders that is on a real
    # collection. Read `tag_identity_disagreements` off a --no-add-artists run
    # before turning the adds loose on it.
    _bump(report.stats, "tag_identity_disagreements")

    # Only a run that may ADD, and that has somewhere to look, acts on it. The
    # CLI gated the whole override on adds and was right to: without them the
    # only reachable outcome is rebinding to an already-monitored sibling,
    # which is a narrow win bought with a rate-limited call per disagreeing
    # folder, on a population of unknown size. The counter above reports it
    # either way -- including from a dry run, which has no lookups at all.
    if not ctx.add_artists or ctx.lookups is None:
        return None

    resolved = resolve_from_tags(ctx.db, ctx.lookups, mb_tags, inv.name,
                                 stats=report.stats, blocks=ctx.blocks)
    candidates = [
        r for r in resolved
        if r.mb_id and r.mb_id != bound_mb
        and _name_matches_credit(r.name, inv.name)
    ]
    if not candidates:
        return None

    ids = _existing_artist_ids(ctx.db, candidates)
    if not ids and ctx.add_artists and not ctx.dry_run:
        ids = _add_resolved(
            ctx.sources_registry, ctx.db, candidates,
            _with_track_signal(ctx, report, inv.reldir, inv),
            monitor_mode=ctx.monitor_mode, stats=report.stats)
    # The add path dedups by name-resolved cross-refs, so a genuinely distinct
    # same-named MB artist can collapse straight back into the very row we are
    # escaping. Rebinding the folder to the same wrong artist fixes nothing and
    # the log line would be a lie.
    ids = [i for i in ids if i != bound_row["id"]]
    if not ids:
        return None
    _bump(report.stats, "artists_rebound_by_tag")
    log.info("rebinding %r from name-bound artist %s (id=%s) to the MB "
             "artist(s) its files name: %s",
             inv.name, bound_row.get("name"), bound_row["id"],
             [r.mb_id for r in candidates])
    return ids


def _rg_match(obs, artist_ids: list, candidates: dict) -> bool:
    """Does rung 1a already bind this album, for free?

    Extracted so the reachability counter above and `match_album`'s rung 1a
    ask the SAME question. Two spellings of one predicate is how a counter
    comes to describe a tier that no longer behaves that way -- and the
    counter is what an operator decides on.
    """
    if not obs.mb_release_group_ids:
        return False
    rg_set = set(obs.mb_release_group_ids)
    for aid in artist_ids:
        for candidate in candidates.get(aid) or []:
            cid = candidate.get("mb_release_group_id")
            if cid and cid in rg_set:
                return True
    return False


def _own_matched_albums(
    db, inv, artist_ids: list, *,
    dry_run: bool, stats: dict,
    # REQUIRED, all three, with no defaults. They used to default to None and
    # that is precisely how the `tag_id` tier's second rung came to be dead
    # code for the life of a release: `resolve_album_id` defaulted, `run_scan`
    # never passed it, everything type-checked and ran, and the tier simply
    # never fired. A caller that has no resolver for one of these must now say
    # `None` out loud, which is a decision in the diff rather than an omission
    # nobody can see. Any tier added here inherits the same rule.
    resolve_album_id, xref, global_lookup,
):
    """Match every album directory under one artist folder and own what hits.

    Returns ``(matched_reldirs, pooled_candidates)``. The pool is handed back
    so the caller can attribute a no-match to a cause without re-querying.

    Returns the set of album reldirs that matched at least one row. Only those
    are cached: a folder that matched nothing is never recorded, so the next
    run retries it (retry-on-no-match). That policy is what stops a folder
    whose artist arrives later from being skipped for ever.

    An album is owned under EVERY artist that lists it, not just the first. A
    collaboration folder resolves to several ids and the release lives in each
    contributor's discography; owning it under one leaves the rest showing it
    as wanted.
    """
    candidates = {aid: db.get_albums_for_artist(aid) for aid in artist_ids}
    # Pooled across every artist this folder bound to, so a near-miss under one
    # collaborator is not mis-reported as an empty discography.
    pooled = [row for aid in artist_ids for row in (candidates.get(aid) or [])]

    pending_own: list = []          # (album_id, path) for set_owned_bulk
    pending_files: list = []        # (album_id, files)
    pending_tags: list = []         # (album_id, track_tags)
    pending_genres: list = []       # (album_id, genres)
    pending_rg: list = []           # (album_id, release_group_id)
    matched_dirs: set = set()

    for obs in inv.albums:
        if obs.is_compilation:
            # A various-artists album is not a single artist's release, so
            # force-fitting it under whichever contributor the folder resolved
            # to would be a wrong owner written silently.
            _bump(stats, "albums_skipped_compilation_tag")
            continue

        # Would this album reach the album-id tier's SECOND rung? That rung
        # costs an upstream call per album, so its population is the number
        # that decides whether the tier is affordable -- and the scan is the
        # only place that can answer exactly, because it is the only place
        # that knows rung 1a missed. Counted whether or not the rung is
        # wired, so a run with no source registry still sizes it.
        if obs.tag_album_ids and not _rg_match(obs, artist_ids, candidates):
            _bump(stats, "upstream_reachable_tag_id")

        # Tier order is the CLI's, and each rung is tried against EVERY
        # resolved artist before the next rung is reached for -- a folder that
        # binds cheaply under the second contributor must not pay for an
        # upstream call just because the first one missed.
        hits: list = []
        for aid in artist_ids:
            found = match_album(obs, candidates.get(aid) or [],
                                resolve_album_id=resolve_album_id)
            if found is not None:
                hits.append((found[0], found[1], None))

        # Same question for the bridge, and here the answer is exact rather
        # than an upper bound: `hits` being empty IS "every free tier missed",
        # which is the condition the bridge is reached under.
        if not hits and any(collectioninv.classify_id(rg) == "musicbrainz"
                            for rg in obs.mb_release_group_ids):
            _bump(stats, "upstream_reachable_xref")

        # Tier 3, only when the free tiers found nothing: it is the one
        # artist-scoped tier that costs an upstream call.
        if not hits and xref is not None:
            for aid in artist_ids:
                bridged = match_album_via_xref(
                    obs, candidates.get(aid) or [], xref=xref, stats=stats)
                if bridged is not None:
                    hits.append((bridged[0], "xref_bridge", bridged[1]))
                    break

        # Tier 4, only when nothing bound under any artist this folder names.
        # Every tier above searches ONE artist's discography; a release
        # credited to several is filed under whichever the sync saw it as,
        # which is routinely not the one the folder is named for.
        if not hits and global_lookup is not None:
            for row in match_album_via_global_id(
                    obs, lookup=global_lookup, stats=stats):
                # `owned` is re-read, because this tier's rows come out of a
                # memo that lives for the WHOLE RUN. Every other tier queries
                # `get_albums_for_artist` fresh per folder; this one caches by
                # (column, value), so a row owned by an earlier folder is still
                # cached as unowned and gets counted as newly owned a second
                # time. The write is idempotent either way -- set_owned_bulk
                # leaves an owned album owned -- so this corrects the REPORT,
                # not the database.
                #
                # One query per tier-4 hit, and tier 4 is only reached when
                # tiers 1-3 all missed. A concurrency window remains and is
                # inherent: two workers can genuinely both observe an album as
                # unowned before either writes. This removes the part that is
                # a stale cache rather than a race.
                fresh = db.get_album(row["id"])
                hits.append(((fresh or row), "global_id", None))

        # One album ROW is one hit, however many artists reached it. Tiers 1-2
        # loop over every resolved artist, and two artist rows whose
        # discographies overlap -- the routine case for a collaboration, and
        # for the duplicate rows the same-named narrowing above exists for --
        # return the SAME row twice. Left undeduped that queues the genres, the
        # manifest and the own write twice and counts the album twice.
        seen_rows: set = set()
        hit_any = False
        for row, tier, resolved_rg in hits:
            if row["id"] in seen_rows:
                continue
            seen_rows.add(row["id"])
            if not hit_any:
                hit_any = True
                _bump(stats, f"albums_matched_via_{tier}")

            # Only the bridge resolved a release-group id, and only it may
            # write one back: a row bound by title has established no such id
            # and must not claim one. Writing it turns this run's upstream
            # lookup into a permanent binding, so the next scan hits the cheap
            # tier instead of paying the bridge again.
            if resolved_rg:
                pending_rg.append((row["id"], resolved_rg))
            if obs.genres:
                pending_genres.append((row["id"], obs.genres))
            if obs.files:
                pending_files.append((row["id"], list(obs.files)))
                # Only when the index was actually read. An empty
                # track_tags means "not read" -- writing it would erase the
                # album's index on every scan run with the flag off.
                if obs.track_tags:
                    pending_tags.append((row["id"], list(obs.track_tags)))

            # The three lines below are per-ALBUM narration, deliberately, and
            # deliberately not gated behind DEBUG. They existed in the CLI this
            # scan replaced; losing them left a real run reporting HOW MANY
            # albums it owned and never WHICH, and a --dry-run re-run cannot
            # answer that because it changes nothing and so cannot confirm what
            # the real run did. An album already owned at the right path --
            # most of a re-scan -- stays silent, or the lines that mean
            # something are buried under the ones that mean nothing changed.
            if row.get("owned"):
                _bump(stats, "albums_already_owned")
                # Backfill or refresh the stored location for albums owned
                # before path reporting existed, or that have since moved.
                if obs.reldir and row.get("path") != obs.reldir:
                    pending_own.append((row["id"], obs.reldir))
                    _bump(stats, "albums_path_updated")
                    if not dry_run:
                        log.info("updated path: %s — %s", inv.name, obs.title)
            else:
                pending_own.append((row["id"], obs.reldir))
                _bump(stats, "albums_marked_owned")
                # Suppressed on a dry run: the [DRY] block below already names
                # every queued write, and "marked owned" would be a lie there
                # as well as a duplicate.
                if not dry_run:
                    log.info("marked owned: %s — %s", inv.name, obs.title)

        if hit_any:
            matched_dirs.add(obs.reldir)
        else:
            _bump(stats, "albums_not_matched")
            # WARNING, as it was before this moved server-side. The summary's
            # `unmatched` list is capped for rendering, so on a large run the
            # page shows a sample and this is the only place the whole set is.
            log.warning("no match: %s — %s", inv.name, obs.title)

    if dry_run:
        for album_id, path in pending_own:
            log.info("[DRY] would own album_id=%s path=%s", album_id, path)
        return matched_dirs, pooled

    # Genres and manifests are pushed for every matched row whether or not it
    # was already owned, so a re-scan after re-tagging refreshes them.
    if pending_genres:
        db.set_album_genres_bulk(pending_genres)
    if pending_files:
        db.set_album_files_bulk(pending_files)
    if pending_tags:
        db.set_album_track_tags_bulk(pending_tags)
        _bump(stats, "tracks_indexed", sum(len(t) for _id, t in pending_tags))
    if pending_own:
        db.set_owned_bulk(pending_own)
    # One row at a time, and AFTER the owns: each backfill is independently
    # refusable (already set, or claimed by a sibling), so folding them into
    # the bulk statement would either lose that check or let one refusal abort
    # the batch.
    for album_id, rg_id in pending_rg:
        db.set_album_release_group_id(album_id, rg_id)
    return matched_dirs, pooled


@dataclass(slots=True, frozen=True)
class _ScanContext:
    """Everything one folder's worker READS. Declared, not captured.

    Frozen because none of it changes once the run starts -- and because the
    one thing this file has repeatedly got wrong is a dependency that was
    supposed to be here and was not. A field cannot be silently absent the way
    a defaulted argument can: `_ScanContext(...)` names all of them at the one
    place they are built, and `lookups=None` there is a decision somebody wrote
    down rather than an omission nobody noticed.
    """

    db: object
    storage: object
    sources_registry: object
    lookups: Optional[SourceLookups]
    #: The operator's blocklist, read ONCE for the run. See
    #: blocklist_snapshot: re-reading it per folder is a correctness bug, not
    #: just a slow one.
    blocks: tuple
    #: Tier 3, tier 1b and tier 4's lookups. The first two are None when there
    #: is no source registry; the third reads the library and always exists.
    xref: Optional[Callable]
    album_tag_resolver: Optional[Callable]
    global_lookup: Callable
    #: album reldir -> signature, from the last successful run. Empty unless
    #: `incremental`.
    cached: dict
    #: `cached` grouped by artist reldir, so each inventory read can be
    #: handed ITS folder's albums without scanning 70k keys per folder.
    #: The storage backend skips the track-tag parse for every album still
    #: at its cached signature -- which is what makes indexing on every
    #: scan affordable. Empty unless `incremental`.
    cached_by_dir: dict
    dry_run: bool
    incremental: bool
    add_artists: bool
    monitor_mode: str
    diagnose: bool
    tag_first: bool
    should_stop: Optional[Callable]


@dataclass(slots=True)
class _ScanReport:
    """Everything one folder's worker WRITES, and the locks over it.

    Split from :class:`_ScanContext` because the two have opposite thread
    disciplines: the context is read-only and shared freely, this is mutated
    from every worker. Keeping them apart is what makes it obvious which is
    which -- in the closure this replaced, twenty-odd names sat in one scope
    with nothing to say that `cached` was safe to read and `unmatched` was not
    safe to append to.

    The counters carry their own lock (see :class:`_Counters`), so `lock` is
    only ever taken for the three report LISTS and is never taken to bump one.
    """

    stats: _Counters = field(default_factory=_Counters)
    degraded: dict = field(default_factory=dict)
    unmatched: list = field(default_factory=list)
    #: Why each folder fell back from its tags to a name search, or resolved
    #: to nothing at all. The resolver is its only writer -- which is how an
    #: unwired resolver made this permanently empty and nobody noticed.
    fallback: list = field(default_factory=list)
    fresh_signatures: list = field(default_factory=list)
    #: Same-named rows a folder's tags narrowed to one, for the merge pass
    #: after the walk. See _merge_same_named_twins.
    twins: list = field(default_factory=list)
    #: `(kind, name, text)` per twin the merge pass considered.
    auto_merges: list = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    signatures_lock: threading.Lock = field(default_factory=threading.Lock)
    #: Set when a worker has waited out the whole retry budget on the
    #: collection agent. Every remaining folder then stops at the same
    #: boundary cancellation uses, so the loop still EXITS NORMALLY and the
    #: signature write after it still runs. Raising instead would skip that
    #: line and throw away everything the run had already earned.
    agent_lost: threading.Event = field(default_factory=threading.Event)
    #: Whether the run has already logged a stub it refused (see
    #: _scan_one_dir). Once per run, not once per album: a confused agent
    #: would otherwise repeat the same line for every album it stubbed.
    #: Read and set only under `lock`.
    stub_mismatch_warned: bool = False
    #: Album reldirs whose stub was refused. Their cached signatures are
    #: forgotten after the walk, or every later run would resend the same
    #: signature, get the same stub and refuse it again. Under `lock`.
    refused_stubs: list = field(default_factory=list)


def _scan_one_dir(ctx: _ScanContext, report: _ScanReport,
                  reldir: str) -> None:
    """Reconcile ONE artist directory. The whole of a worker's job.

    Module-level and explicitly parameterised, where this was a closure
    inside `run_scan` capturing some twenty names. That is not a style
    preference: every defect found in this file during the 2026-09-09
    review and its follow-up was the same shape -- something that should
    have been wired was not, and nothing showed it. `lookups` was never
    passed, the album-id resolver was never built, the blocklist was
    re-read per folder, the track signal was read for folders that
    discarded it. A closure has no surface to review, so "is this wired?"
    is answered by reading the enclosing function top to bottom and
    hoping. :class:`_ScanContext` makes it a signature instead.
    """
    if ctx.should_stop is not None and ctx.should_stop():
        # Checked before the inventory read, which is the expensive half:
        # on a remote collection it is a network round trip per folder.
        _bump(report.stats, "artist_dirs_cancelled")
        return
    if report.agent_lost.is_set():
        # Another worker already waited out the whole budget. Re-proving it
        # folder by folder would cost the budget again for each of them --
        # on a collection this size the run would never end.
        _bump(report.stats, "artist_dirs_skipped_agent_down")
        with report.lock:
            report.degraded.setdefault("agent_unreachable", []).append(reldir)
        return
    try:
        # WITHOUT the track signal. Nothing on this pass reads it: it is
        # consumed only by _reference_set_from_inventory, whose only caller
        # is _add_resolved, and the folder that reaches _add_resolved
        # re-asks for it below. Measured 2026-09-10 on the production
        # collection: it was 87% of all per-folder work, 1.523s -> 0.215s
        # per folder, ~10.5h -> ~89min for 24,916 folders.
        #
        # WITH the track tags, always: the index (m041) is maintained by
        # every scan. That is the same full parse the signal is, and it is
        # affordable only because of `known_signatures` -- the backend
        # skips it for every album still at its cached signature, so an
        # incremental scan parses only the albums that changed.
        inv = _with_agent_retry(
            lambda: ctx.storage.inventory(
                reldir, with_track_signal=False,
                with_track_tags=True,
                known_signatures=ctx.cached_by_dir.get(reldir)),
            what=f"inventory of {reldir}",
            # Also give up the moment a SIBLING worker declares the agent
            # gone. Without that, every worker already inside a wait serves
            # out its own full budget before noticing, so the run's tail is
            # one budget per in-flight worker instead of one for the run.
            should_stop=lambda: (
                (ctx.should_stop is not None and ctx.should_stop())
                or report.agent_lost.is_set()
            ),
        )
    except CollectionUnavailable as exc:
        # Two ways to get here, and they are not the same event.
        #
        # The operator cancelled while we waited: this folder was abandoned,
        # not refused. Counting it as agent-down would show them a list of
        # "unreachable" folders for a run they stopped themselves, and send
        # them to debug an agent that was fine.
        if ctx.should_stop is not None and ctx.should_stop():
            _bump(report.stats, "artist_dirs_cancelled")
            return
        # Otherwise the agent stayed unreachable for the whole budget. That
        # is no longer one unreadable folder -- it is the collection being
        # gone -- so stop the run at the next boundary rather than marching
        # through every remaining folder waiting out the budget on each.
        #
        # Test-and-set under the report lock, not `is_set()` then `set()`:
        # every worker reaches this within a few seconds of the others, so
        # the unguarded version logs the same error once per worker.
        with report.lock:
            first = not report.agent_lost.is_set()
            report.agent_lost.set()
            report.degraded.setdefault("agent_unreachable", []).append(reldir)
        if first:
            log.error(
                "collection agent unreachable for %.0fs at %s; stopping "
                "the scan. Folders already done keep their signatures, "
                "so the next run resumes rather than restarting: %s",
                AGENT_RETRY_BUDGET_S, reldir, exc,
            )
        _bump(report.stats, "artist_dirs_skipped_agent_down")
        return
    except OSError as exc:
        # One unreadable folder is not a failed run. It is not cached
        # either, so the next run retries it.
        _bump(report.stats, "artist_dirs_failed")
        with report.lock:
            report.degraded.setdefault("inventory_failed", []).append(reldir)
        log.warning("could not read %s: %s", reldir, exc)
        return

    if not inv.albums:
        _bump(report.stats, "artist_dirs_empty")
        return

    # The incremental filter runs BEFORE the blocklist check and before
    # any resolution, because an unchanged folder needs neither.
    #
    # A STUB (`unchanged`) is dropped whatever the cache says. The agent
    # stubs an album only at a signature this server sent it, so a stub is
    # always cache-equal today -- but one that got through would be matched
    # by title alone, none of its tag evidence read, and its signature cached
    # as if it had been. So the disagreement is refused, counted, listed by
    # album on the report, said once per run -- and the album's cached
    # signature is forgotten after the walk (run_scan), so the next run asks
    # for a full read instead of resending the map that produced the stub.
    pending = []
    skipped = 0
    refused: list = []
    for a in inv.albums:
        cache_equal = (ctx.incremental
                       and ctx.cached.get(a.reldir) == a.signature)
        if cache_equal:
            skipped += 1
        elif a.unchanged:
            refused.append(a.reldir)
        else:
            pending.append(a)
    if skipped:
        _bump(report.stats, "albums_skipped_unchanged", skipped)
    if refused:
        _bump(report.stats, "albums_skipped_stub_mismatch", len(refused))
        with report.lock:
            first = not report.stub_mismatch_warned
            report.stub_mismatch_warned = True
            report.refused_stubs.extend(refused)
            report.degraded.setdefault("stub_refused", []).extend(refused)
        if first:
            log.warning(
                "collection agent sent a stub for %s at a signature this "
                "scan does not hold; refused, not matched, and its cached "
                "signature will be forgotten so the next run reads it in "
                "full. Every refused album is listed under 'stub_refused' in "
                "the result. The agent and server disagree about the cache "
                "-- check both are current.", refused[0])
    if not pending:
        return
    inv = collectioninv.ArtistInventory(
        version=inv.version, reldir=inv.reldir, name=inv.name,
        albums=pending)

    if is_blocked_dir(ctx.db, inv.name, blocks=ctx.blocks):
        # A bucket folder is never name-bound: it would latch onto a
        # same-named monitored row and every album under it would read
        # back as not in that artist's discography.
        _bump(report.stats, "artist_dirs_blocked")
        hold_as_local(ctx.db, inv, dry_run=ctx.dry_run)
        with report.signatures_lock:
            report.fresh_signatures.extend(
                (a.reldir, a.signature) for a in inv.albums if a.signature)
        return

    # The artist ids the folder's own files carry. Read once: both the
    # same-named narrowing and the identity ladder want them, and they are
    # already parsed onto the observations.
    tag_ids = sorted({tid for a in inv.albums for tid in a.artist_ids})

    # Cheapest binding first: a folder whose name already names a
    # monitored artist needs no upstream call at all. When SEVERAL rows
    # share the name, the folder's own tags decide between them -- also
    # free -- and if they cannot, it refuses and falls through rather than
    # latching onto whichever row came first.
    twins: list = []
    bound_rows = _name_bound_rows(ctx.db, inv.name, tag_ids,
                                  stats=report.stats, twins=twins)
    if twins:
        with report.lock:
            report.twins.extend(twins)
    artist_ids = [row["id"] for row in bound_rows]

    # Bound by name, but the files' own MusicBrainz artist id names
    # somebody else who ALSO answers to that name. Prefer the tag: a
    # same-named row capturing a folder by string match is how a whole
    # discography reads back as "not in this artist's discography" while
    # the binding looks perfectly healthy.
    #
    # Entered whatever `add_artists` says AND whatever lookups are available,
    # because detecting the disagreement needs neither -- it is a set
    # comparison against ids already parsed off the observations. The function
    # counts it, then decides whether it can act. Gating the entry on
    # `lookups` (as this did) meant a dry run, which is exactly the cheap
    # place to size the population, could never report it.
    if artist_ids and not ctx.tag_first and len(bound_rows) == 1:
        override = _tag_identity_override(
            ctx, report, inv, bound_rows[0], tag_ids)
        if override:
            artist_ids = override

    # Nothing bound by name: ask the identity ladder.
    if ctx.tag_first or not artist_ids:
        resolved = []
        reasons: list = []
        if ctx.lookups is not None and (tag_ids or ctx.add_artists):
            resolved = resolve_artist_identity(
                ctx.db, ctx.lookups, inv.name, tag_ids,
                reasons=reasons if ctx.diagnose else None, stats=report.stats,
                blocks=ctx.blocks)
        if reasons:
            with report.lock:
                report.fallback.append((inv.name, sorted(reasons)))
        # REPLACE the name binding only when resolution actually produced
        # one. Assigning unconditionally discards a perfectly good name
        # binding whenever the tags resolve to nothing -- which under
        # `tag_first` is every folder whose files carry no id, and
        # `tag_first` is the documented replacement for
        # `import-collection`.
        resolved_ids = _existing_artist_ids(ctx.db, resolved)
        if (not resolved_ids and ctx.add_artists and resolved
                and not ctx.dry_run):
            resolved_ids = _add_resolved(
                ctx.sources_registry, ctx.db, resolved,
                _with_track_signal(ctx, report, reldir, inv),
                monitor_mode=ctx.monitor_mode, stats=report.stats)
        if resolved_ids:
            artist_ids = resolved_ids

    if not artist_ids:
        _bump(report.stats, "artist_dirs_unresolved")
        with report.lock:
            report.degraded.setdefault("unresolved", []).append(inv.name)
        return

    matched, pooled = _own_matched_albums(
        ctx.db, inv, artist_ids, dry_run=ctx.dry_run, stats=report.stats,
        resolve_album_id=ctx.album_tag_resolver,
        xref=ctx.xref, global_lookup=ctx.global_lookup)

    # RETRY-ON-NO-MATCH: only directories that actually matched are
    # cached. A folder that matched nothing is retried next run.
    with report.signatures_lock:
        report.fresh_signatures.extend(
            (a.reldir, a.signature) for a in inv.albums
            if a.reldir in matched and a.signature)
    if ctx.diagnose:
        # Attribute each no-match to its cause rather than only listing it.
        # "which guard or gap was responsible" is the actionable half, and
        # it is the reason the flag is worth running: a run reporting 400
        # unmatched albums is noise, one reporting "312 digit-mismatch" is
        # a fix.
        for a in inv.albums:
            if a.reldir in matched:
                continue
            diag = _classify_no_match(a.title, a.year, pooled)
            with report.lock:
                report.unmatched.append(
                    (inv.name, a.title, a.year, diag.reason,
                     diag.closest, round(diag.ratio, 3)))
                _bump(report.stats, f"no_match__{diag.reason}")

def _group_by_artist_dir(cached: dict) -> dict:
    """`{album reldir: signature}` -> `{artist reldir: {album reldir: sig}}`.

    An album folder is a direct child of its artist folder -- that is what
    `inventory_for_artist_dir` enumerates -- so the artist is everything
    before the last slash.
    """
    grouped: dict = {}
    for album_rel, sig in cached.items():
        artist_rel = album_rel.rsplit("/", 1)[0]
        grouped.setdefault(artist_rel, {})[album_rel] = sig
    return grouped


def run_scan(
    sources_registry, db, storage_backend, *,
    dry_run: bool = False,
    incremental: bool = False,
    add_artists: bool = True,
    monitor_mode: str = "all",
    workers: int = 1,
    diagnose: bool = False,
    tag_first: bool = False,
    album_id_tier: bool = False,
    root_key: Optional[str] = None,
    lookups: Optional[SourceLookups] = None,
    progress: Optional[Callable] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    merge_guard: Optional[Callable] = None,
    artist_dirs: Optional[list] = None,
) -> dict:
    """Walk the collection through the storage seam and reconcile ownership.

    `storage_backend` is a `storage.Storage`. This function never learns which
    one it is, which is the whole reason one implementation covers both the
    local mount and the remote agent.

    **Ownership only ever goes one way.** Nothing here un-owns an album. That
    is what makes a partial or failed run safe by construction, and it is why
    the error handling below can be as simple as it is.

    **The collection is read before anything is written.** If the backend
    cannot answer, the run raises ScanAborted having recorded NO signatures --
    otherwise the next `--incremental` run would skip folders this one never
    looked at, and that miss would be permanent.

    **Every run maintains the per-file track index (m041).** It was the
    `index_tracks` option, off by default, and forgetting it on a scan that
    imported albums left them unindexed for good: that scan cached their
    signatures, so later indexing runs skipped them. Reading every file's
    tags is 87% of a folder's read cost (0.215s -> 1.523s per folder), so
    it is affordable on every run only under `incremental`, where each
    folder's cached signatures go to the backend and only CHANGED albums
    are tag-read. A run WITHOUT `incremental` re-reads every file in the
    collection -- ~10.5h on production -- and that is the way to rebuild
    the whole index.

    `lookups` DEFAULTS TO ONE BUILT FROM `sources_registry`, and that default
    is load-bearing rather than a convenience. When it was `None`, every caller
    in the tree omitted the argument and three things were silently off in
    production for as long as that lasted: artist resolution never ran (so
    `add_artists=True` added nothing), the `--diagnose` fallback report was
    permanently empty (the resolver is its only writer), and the `xref_bridge`
    and `tag_id` tiers never activated. A green suite and a clean differential
    coexisted with it because every test injected the dependency that
    production did not supply.

    Passing `sources_registry=None` is the one legitimate way to switch all of
    that off -- `tools/scan_dryrun.py` does it deliberately, to run with no
    server and make no upstream call -- so the run says which it was in
    `lookups_available` rather than leaving it to be inferred.

    `album_id_tier` turns on the SECOND rung of the `tag_id` tier -- the one
    that resolves a beets-unified album id through an upstream lookup. It is
    OFF by default, and that default is measured.

    Measured on the production collection 2026-09-10 (24,916 folders, 70,667
    albums): 7,906 albums reach this rung, of which **7,829 -- 99% -- already
    bind correctly by title**. It matches within the artist's own candidate
    set, so `not-in-discography` (59 of the 75 misses) is out of its reach by
    construction; that is tier 4's job. Its real upside is therefore the
    remaining **16 albums, 0.023% of the collection**, bought with 7,906
    MusicBrainz release lookups -- up to 15,812 if the tags are numeric, since
    those probe Deezer AND Discogs -- which is 10 to 20 minutes added to a
    23.6-minute scan at 13 proxy IPs.

    It also takes FIRST REFUSAL on those 7,829 working title matches, because
    an id tier deliberately runs ahead of the title tier. That is the right
    order for rung 1a, which is free and exact; it is a poor trade here.

    Rung 1a -- the free, exact release-group match -- is unaffected and always
    runs; it is what binds 62,729 of the 70,667 albums.

    `should_stop` is polled at each folder boundary; when it answers True the
    remaining folders are skipped and the run returns normally, reporting
    `cancelled`. A full scan can take hours, and without this the only way to
    stop one was to restart the container. Stopping between folders rather
    than mid-flight is what makes it safe: what has been written is a PREFIX
    of what the full run would have written, and the folders never reached
    have no signature, so the next run does them.

    `merge_guard` is a zero-argument callable returning a context manager
    that yields whether the artist-sync locks were taken; the same-named-row
    merge pass after the walk runs under it, and merges nothing when it
    yields False. The web and API doors pass `web.artist_rewrite_guard`.
    None means no locking, which is right only where nothing else writes.

    `artist_dirs` makes the run TARGETED: those artist folders instead of
    the collection listing, and nothing else changes. autotag.sh passes the
    folders beets just imported into, so a post-import scan costs one
    inventory call per folder instead of a walk of all ~35k. Safe by the same
    properties that make a cancelled run safe: ownership only goes one way,
    and signatures are only upserted for folders that were read, so the
    folders left out keep theirs. A name that is not there comes back from
    the backend as OSError and lands in `inventory_failed`, uncached. It
    cannot see anything outside the list, so a periodic full run is still
    needed for out-of-band edits.
    """
    if root_key is None:
        root_key = db_module.DEFAULT_SCAN_ROOT_KEY

    if lookups is None and sources_registry is not None:
        lookups = _SourceLookups(sources_registry)
    if lookups is None:
        log.warning(
            "scanning with no source lookups: artist resolution, the "
            "cross-namespace bridge and the album-id tier are all disabled "
            "for this run")

    report = _ScanReport()
    stats = report.stats

    targeted = artist_dirs is not None
    if targeted:
        artist_dirs = sorted(set(artist_dirs))
    else:
        try:
            # Retried, because a scan that dies in its first second to a blip
            # is the most expensive possible failure: nothing is written, so
            # the whole run has to start over.
            artist_dirs = _with_agent_retry(
                storage_backend.list_artist_dirs,
                what="listing the collection",
                should_stop=should_stop,
            )
        except (CollectionUnavailable, CollectionReadTimeout) as exc:
            # A slow listing is not retried (see CollectionReadTimeout) but
            # it aborts the run just the same: there is nothing to scan
            # without it.
            #
            # The listing can now wait minutes before failing, which is
            # exactly when an operator watching a stalled panel presses
            # Cancel. Reporting that as ScanAborted would put "check the
            # collection agent or the music mount" in front of someone whose
            # agent is merely slow, for a run they stopped on purpose. Nothing
            # was scanned either way; the difference is entirely in what the
            # operator is told to go and do.
            if should_stop is not None and should_stop():
                log.warning(
                    "scan cancelled while waiting for the collection to "
                    "answer; nothing was scanned and nothing was changed: %s",
                    exc,
                )
                return _summary(report.stats, report.degraded,
                                report.unmatched, report.fallback, 0,
                                dry_run=dry_run,
                                lookups_available=lookups is not None,
                                cancelled=True)
            raise ScanAborted(
                f"could not read the collection, so nothing was scanned: {exc}"
            ) from exc
        except OSError as exc:
            raise ScanAborted(
                f"could not read the collection, so nothing was scanned: {exc}"
            ) from exc

    # ONE memo per run, shared by every worker. Both tiers are dominated by
    # repeated lookups of the same ids -- a release group appears once per album
    # folder that carries it -- and a per-folder cache would miss every one of
    # those. Negatives are cached, failures are not (see _Memo).
    xref = None
    album_tag_resolver = None
    if lookups is not None:
        xref = _Memo(lambda rg_id: lookups.mb_release_group_xref(rg_id),
                     empty=None)
    # Tier 1b, OFF BY DEFAULT and measured rather than assumed -- see
    # `album_id_tier` in run_scan's docstring. `upstream_reachable_tag_id` in
    # any run's stats is how many albums would reach it, so the trade can be
    # re-derived on a different collection instead of inherited from this one.
    #
    # Memoised on (tag_id, title) when it IS on, though the cache pays off
    # far less often than the bridge's: an album id is unique to one release,
    # so it only saves the duplicate copies of a release that appear under
    # several artist folders.
    if lookups is not None and album_id_tier:
        album_tag_resolver = _Memo(
            lambda tag_id, title: resolve_album_tag_id(
                lookups, tag_id, title, stats=stats),
            empty=None)
    # The global-id tier reads the LIBRARY, not an upstream source, so it costs
    # nothing and is safe in a dry run -- unlike the two above, which are gated
    # on having lookups at all.
    global_lookup = _Memo(
        lambda column, value: db.find_albums_by_source_id(**{column: value}),
        empty=[])

    # ONE read of the operator's blocklist for the whole run, before any
    # worker starts. See blocklist_snapshot: this is a correctness property,
    # not a saved query -- a mid-run edit must not leave one worker refusing a
    # name another already admitted.
    blocks = blocklist_snapshot(db)

    if not incremental:
        cached = {}
    elif targeted:
        # Only the listed folders' albums: a post-import scan of three
        # folders must not load and group every signature in the collection.
        cached = db.get_scan_signatures(root_key, artist_dirs=artist_dirs)
    else:
        cached = db.get_scan_signatures(root_key)
    total = len(artist_dirs)
    if progress is not None:
        progress(0, total)

    done = 0

    # ONE place where every dependency a worker reads is named. If a future
    # tier needs something, it is added here or it does not exist -- which is
    # the whole point of the type: the defects this file has had were all a
    # dependency that was meant to be wired and silently was not.
    ctx = _ScanContext(
        db=db,
        storage=storage_backend,
        sources_registry=sources_registry,
        lookups=lookups,
        blocks=blocks,
        xref=xref,
        album_tag_resolver=album_tag_resolver,
        global_lookup=global_lookup,
        cached=cached,
        cached_by_dir=_group_by_artist_dir(cached),
        dry_run=dry_run,
        incremental=incremental,
        add_artists=add_artists,
        monitor_mode=monitor_mode,
        diagnose=diagnose,
        tag_first=tag_first,
        should_stop=should_stop,
    )

    def _run_one(reldir: str) -> None:
        _scan_one_dir(ctx, report, reldir)


    # ONE pool for the whole scan, never one per artist. A pool per artist
    # leaks a SQLite connection per thread and exhausts file descriptors --
    # it surfaces as "unable to open database file", which reads like a
    # database fault rather than the resource leak it is.
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for _ in pool.map(_run_one, artist_dirs):
                done += 1
                if progress is not None:
                    progress(done, total)
    else:
        for reldir in artist_dirs:
            _run_one(reldir)
            done += 1
            if progress is not None:
                progress(done, total)

    if report.fresh_signatures and not dry_run:
        db.set_scan_signatures(root_key, report.fresh_signatures)
    # A refused stub's album was never read, so it records nothing above --
    # and its OLD signature must go too, or the next run resends it and
    # gets the same stub. See _scan_one_dir.
    if report.refused_stubs and not dry_run:
        db.forget_scan_signatures(root_key, report.refused_stubs)

    # After the signatures, so a merge that raises cannot cost the run the
    # work it already finished. Run even on a cancelled or agent-lost scan:
    # each twin was proved by a folder that WAS read.
    _merge_same_named_twins(db, report.twins, lookups=lookups,
                            guard=merge_guard, blocks=blocks,
                            stats=report.stats,
                            dry_run=dry_run, outcomes=report.auto_merges)

    cancelled = should_stop is not None and should_stop()
    if cancelled:
        log.warning("scan cancelled: %d of %d artist folders were not visited",
                    stats.get("artist_dirs_cancelled", 0), total)
    agent_lost = report.agent_lost.is_set()
    if agent_lost:
        log.warning(
            "scan stopped early: the collection agent went away and stayed "
            "away; %d of %d artist folders were not visited. What was done "
            "kept its signatures, so the next run resumes from there.",
            stats.get("artist_dirs_skipped_agent_down", 0), total,
        )
    return _summary(report.stats, report.degraded, report.unmatched,
                    report.fallback, total, auto_merges=report.auto_merges,
                    dry_run=dry_run, lookups_available=lookups is not None,
                    cancelled=cancelled, agent_lost=agent_lost)


def _add_resolved(
    sources_registry, db, resolved_list: list, inv, *,
    monitor_mode: str, stats: dict,
) -> list:
    """Add the artists a folder resolved to, and return their local ids.

    Goes straight to `sync.add_and_sync_artist`, which already does dedup ->
    resolve missing cross-refs by name -> add -> initial sync. The CLI wrapped
    this in a POST, a 409 contract and a timeout recovery, none of which mean
    anything in process.
    """
    from sync import add_and_sync_artist

    reference_set = _reference_set_from_inventory(inv)
    ids: list = []
    for resolved in resolved_list:
        # Narrowed PER ARTIST. One set is built for the folder; handing it
        # whole to each artist the folder resolves to would identify the
        # guests as the lead.
        lead_set = _reference_set_for_lead(reference_set, resolved)
        try:
            result = add_and_sync_artist(
                sources_registry, db,
                source=resolved.source,
                source_artist_id=resolved.source_artist_id,
                name=resolved.name,
                thumb=resolved.thumb,
                discogs_id=resolved.discogs_id,
                mb_id=resolved.mb_id,
                deezer_id=resolved.deezer_id,
                monitor_mode=monitor_mode,
                origins=dict(resolved.origins) if resolved.origins else None,
                reference_set=lead_set,
                # A folder-driven resolver guesses identities in bulk, so one
                # whose sources hold no releases at all is a wrong guess, not
                # an artist we failed to sync. Keeping it stamps synced_at,
                # which puts the shell permanently outside the windows that
                # would revisit it.
                drop_if_empty=True,
            )
        except Exception:
            log.exception("failed to add %s", resolved.name)
            _bump(stats, "artists_add_failed")
            continue
        status = result.get("status")
        if status == "empty":
            _bump(stats, "artists_dropped_empty")
            continue
        artist_id = result.get("artist_id")
        if artist_id is not None:
            _bump(stats, "artists_added" if status == "ok" else "artists_existed")
            ids.append(artist_id)
    return ids


def _summary(stats, degraded, unmatched, fallback, total, *,
             dry_run: bool, lookups_available: bool = True,
             cancelled: bool = False, agent_lost: bool = False,
             auto_merges: tuple = ()) -> dict:
    """The run's outcome, capped so a 600k-track scan cannot render a page
    that has to be scrolled past to reach the numbers.

    Sorted BEFORE truncating, so what survives is the head of a stable order
    rather than whichever threads happened to finish first.
    """
    return {
        "dry_run": dry_run,
        # A stop the operator asked for, not a failure: what was written is a
        # prefix of a full run, and the folders never visited kept no
        # signature, so the next run picks them up.
        "cancelled": cancelled,
        # The collection agent went away mid-run and did not come back within
        # the retry budget. A sibling of `cancelled`, not of an error: the run
        # stopped the same orderly way, so what it finished is written and
        # keeps its signatures. Distinguished from `cancelled` because nobody
        # asked for this one, and the operator's next move is the agent.
        "agent_lost": agent_lost,
        # Whether this run could reach the sources at all. False means artist
        # resolution, the cross-namespace bridge and the album-id tier were
        # all off -- legitimate for `scan_dryrun`, and the tell for the class
        # of defect where a caller forgot to hand the runner a registry.
        "lookups_available": lookups_available,
        "artist_dirs": total,
        "stats": dict(sorted(stats.items())),
        "degraded": {
            key: sorted(values)[:MAX_RESULT_DETAILS]
            for key, values in sorted(degraded.items())
        },
        "degraded_counts": {k: len(v) for k, v in sorted(degraded.items())},
        "unmatched": sorted(unmatched)[:MAX_RESULT_NAMES],
        "unmatched_total": len(unmatched),
        # The no-match causes, lifted out of `stats` so the renderer is handed
        # a breakdown rather than left to parse stat-key prefixes. "312 albums
        # matched nothing" is noise; "312 digit-mismatch" is a fix.
        "no_match_causes": {
            key[len("no_match__"):]: value
            for key, value in sorted(stats.items())
            if key.startswith("no_match__")
        },
        # The CLI wrote this to a TSV via --fallback-report. Here it rides in
        # the summary, so it reaches the page and the API without an operator
        # having to know a flag exists.
        "fallback": sorted(fallback)[:MAX_RESULT_NAMES],
        "fallback_total": len(fallback),
        # Same-named artist rows the run merged, and the ones it refused to.
        # The refusals are the operator's list for the Merge/Split page; the
        # merges are the only record of an unattended, irreversible action
        # that survives the log rotating.
        **{
            key: sorted((name, text) for kind, name, text in auto_merges
                        if kind in kinds)[:MAX_RESULT_NAMES]
            for key, kinds in (("auto_merged", ("merged", "dry_run")),
                               ("auto_merge_refused", ("refused",)))
        },
        "auto_merged_total": sum(
            1 for kind, _n, _t in auto_merges if kind in ("merged", "dry_run")),
        "auto_merge_refused_total": sum(
            1 for kind, _n, _t in auto_merges if kind == "refused"),
    }


# ---------------------------------------------------------------------------
# The reference set: the evidence a folder carries about who its artist is
#
# Ported from the CLI, which is where all three of these lived. The narrowing
# rule matters more than it looks: without it one folder's evidence is handed
# to every artist that folder resolves to, which identifies the guests as the
# lead. The CLI recorded the measured cost -- 11 of 553 applied corrections
# wrote another artist's id, and non-lead reference sets accounted for 69.4%
# of all defended overturns.
# ---------------------------------------------------------------------------

#: A release carrying only a title is not evidence -- a title is what the name
#: search already gives us. Mirrors referenceset._EVIDENCE_KEYS.
_EVIDENCE_KEYS = ("artist_id", "release_id", "release_group_id", "isrc",
                  "barcode", "catalognum", "track_titles")


def _artist_holds_tag_id(resolved, tag_id) -> bool:
    """Is `tag_id` one of the ids this row is bound to?

    Checked against every id the row carries, not just `source_artist_id`: a
    tag MBID can resolve to a Discogs-anchored row, and then the credit's id
    lives in `mb_id` while the anchor lives elsewhere.
    """
    if tag_id is None:
        return False
    want = str(tag_id)
    return any(
        value is not None and str(value) == want
        for value in (resolved.source_artist_id, resolved.mb_id,
                      resolved.discogs_id, resolved.deezer_id)
    )


def _reference_release_from_album(obs) -> dict:
    """One album observation as a wire-shaped reference release.

    The namespace travels with the keys: a catalogue number is only a key
    inside the source that issued its spelling, so the identity gate must
    never fan one string at all three sources. beets writes a whole id triple
    from exactly one namespace, so classifying the artist id classifies the
    row.
    """
    artist_id = obs.artist_ids[0] if obs.artist_ids else None
    source = None
    if artist_id and collectioninv.classify_id(artist_id) == "musicbrainz":
        source = "musicbrainz"
    # A numeric id is Deezer OR Discogs and the tag does not say which. Left
    # unset rather than guessed: unset makes the server skip the namespaced
    # routes, a wrong guess makes it look up nonsense in the wrong namespace.

    release: dict = {
        "title": obs.title,
        "year": obs.year,
        "source": source,
        "artist_id": artist_id,
        # The WHOLE credit, not just the artist we resolve as. `artist_id`
        # stays the first entry and keeps its meaning -- identity -- while
        # this records that the release names others too. Sent only when it
        # names more than one; a single-artist credit adds nothing.
        "credited_artist_ids": (list(obs.artist_ids)
                                if len(obs.artist_ids) > 1 else None),
        "release_id": obs.tag_album_ids[0] if obs.tag_album_ids else None,
        "release_group_id": (obs.mb_release_group_ids[0]
                             if obs.mb_release_group_ids else None),
        "isrc": obs.isrc,
        "barcode": obs.barcode,
        "catalognum": obs.catalognum,
        "label": obs.label,
    }
    if obs.track_titles:
        release["track_titles"] = list(obs.track_titles)
        if obs.track_durations:
            release["track_durations"] = list(obs.track_durations)
    return {k: v for k, v in release.items() if v not in (None, "", [], {})}


def _reference_set_from_inventory(inv) -> Optional[dict]:
    """Every album in the folder, as a reference set.

    Not just the album being resolved: the whole artist directory arrives at
    once, which is what makes a strict two-release corroboration reachable at
    add time rather than only the single-release fallback.

    Compilations are excluded -- a various-artists release resolves to "Various
    Artists" or an arbitrary contributor, so including one would argue for the
    wrong artist. A release carrying only a title is omitted, because a title
    is what a name search already gives us.
    """
    releases = []
    for obs in inv.albums:
        if obs.is_compilation:
            continue
        release = _reference_release_from_album(obs)
        if any(key in release for key in _EVIDENCE_KEYS):
            releases.append(release)
    if not releases:
        return None
    return referenceset.build("files", releases)


def _reference_set_for_lead(reference_set: Optional[dict], resolved):
    """`reference_set` narrowed to the releases THIS row actually leads.

    A row credited on a release but not FIRST is a participant, not the
    subject: identity anchors on the credit's first entry, so such a release is
    evidence about whoever leads it. Handing one folder's set to every artist
    the folder resolves to therefore identifies the guests as the lead --
    correctly, and uselessly.

    **The rule is position, not participation.** "Drop a release whose credit
    does not NAME this row" was the earlier formulation and it is inert: the
    credit names the row on nearly every owned album. Measured cost of the
    position rule being absent: 11 of 553 applied corrections wrote another
    artist's id, and non-lead reference sets account for 69.4% of all defended
    overturns.

    A single-name credit carries no `credited_artist_ids` and is kept untouched
    -- there is no lead question to answer. Returns None when nothing survives,
    which is the correct outcome and not a failure: the files say nothing about
    that row's own identity, so the gate should refuse rather than prove
    somebody else.

    NEVER mutates its argument. One set is built per folder and handed to every
    artist in it, so filtering in place would let the first artist's verdict
    decide everyone else's.
    """
    if not reference_set:
        return reference_set
    releases = reference_set.get("releases") or []
    kept = [
        release for release in releases
        if len(release.get("credited_artist_ids") or ()) < 2
        or _artist_holds_tag_id(resolved, release["credited_artist_ids"][0])
    ]
    if not kept:
        return None
    if len(kept) == len(releases):
        return reference_set
    return {**reference_set, "releases": kept}
