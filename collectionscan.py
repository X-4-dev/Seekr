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
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

import collectioninv
import db as db_module
import referenceset
from matching import (
    _classify_no_match,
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
    """

    def __init__(self, fetch: Callable):
        self._fetch = fetch
        self._cache: dict = {}
        self._lock = threading.Lock()

    def __call__(self, *key):
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        try:
            value = self._fetch(*key)
        except LookupFailed:
            return None if len(key) == 1 else []
        with self._lock:
            self._cache[key] = value
        return value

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

    def mb_release_group_xref(self, rg_id: str) -> Optional[dict]:
        """{deezer_album_id, discogs_master_id, discogs_release_id} for a
        MusicBrainz release group, from its url-rels. None when the release
        group is unknown or carries no external links."""
        ...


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
    genres = [
        (by_title[a.title.strip()], a.genres)
        for a in inv.albums
        if a.genres and a.title.strip() in by_title
    ]
    if genres:
        db.set_album_genres_bulk(genres)
    return artist_id



def _artist_ids_by_name(db, name: str) -> list:
    """Local artist ids for a folder name that already names a monitored row.

    Refuses to answer when SEVERAL rows share the normalised name. MusicBrainz
    genuinely holds distinct artists of one name, and the discovery importers
    mint a bare-MB twin beside an established row, so a real library has
    hundreds of such collisions. Picking one is how a folder latches onto the
    wrong artist and every album under it reads back as not in its discography
    -- and nothing downstream can tell that from a correct bind.

    When it refuses, the caller falls through to the identity ladder, which has
    the files' own tags to narrow with.
    """
    rows = db.artists_by_normalized_name(normalize_title(name))
    if len(rows) != 1:
        return []
    return [rows[0]["id"]]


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


def _own_matched_albums(
    db, inv, artist_ids: list, *,
    dry_run: bool, stats: dict, resolve_tag_id=None,
    xref=None, global_lookup=None,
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

        # Tier order is the CLI's, and each rung is tried against EVERY
        # resolved artist before the next rung is reached for -- a folder that
        # binds cheaply under the second contributor must not pay for an
        # upstream call just because the first one missed.
        hits: list = []
        for aid in artist_ids:
            found = match_album(obs, candidates.get(aid) or [],
                                resolve_tag_id=resolve_tag_id)
            if found is not None:
                hits.append((found[0], found[1], None))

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
                hits.append((row, "global_id", None))

        hit_any = False
        for row, tier, resolved_rg in hits:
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

            if row.get("owned"):
                _bump(stats, "albums_already_owned")
                # Backfill or refresh the stored location for albums owned
                # before path reporting existed, or that have since moved.
                if obs.reldir and row.get("path") != obs.reldir:
                    pending_own.append((row["id"], obs.reldir))
                    _bump(stats, "albums_path_updated")
            else:
                pending_own.append((row["id"], obs.reldir))
                _bump(stats, "albums_marked_owned")

        if hit_any:
            matched_dirs.add(obs.reldir)
        else:
            _bump(stats, "albums_not_matched")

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
    if pending_own:
        db.set_owned_bulk(pending_own)
    # One row at a time, and AFTER the owns: each backfill is independently
    # refusable (already set, or claimed by a sibling), so folding them into
    # the bulk statement would either lose that check or let one refusal abort
    # the batch.
    for album_id, rg_id in pending_rg:
        db.set_album_release_group_id(album_id, rg_id)
    return matched_dirs, pooled


def run_scan(
    sources_registry, db, storage_backend, *,
    dry_run: bool = False,
    incremental: bool = False,
    add_artists: bool = True,
    monitor_mode: str = "all",
    workers: int = 1,
    diagnose: bool = False,
    tag_first: bool = False,
    root_key: Optional[str] = None,
    lookups: Optional[SourceLookups] = None,
    progress: Optional[Callable] = None,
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
    """
    if root_key is None:
        root_key = db_module.DEFAULT_SCAN_ROOT_KEY

    stats: dict = {}
    degraded: dict = {}
    unmatched: list = []
    # Why each folder fell back from its tags to a name search, or resolved to
    # nothing at all. The resolver already produces these -- the CLI exposed
    # them as `import-collection --fallback-report` -- and without them a
    # folder that failed to bind is reported only as "unresolved", which says
    # what happened and not why.
    fallback: list = []

    try:
        artist_dirs = storage_backend.list_artist_dirs()
    except OSError as exc:
        raise ScanAborted(
            f"could not read the collection, so nothing was scanned: {exc}"
        ) from exc

    # ONE memo per run, shared by every worker. Both tiers are dominated by
    # repeated lookups of the same ids -- a release group appears once per album
    # folder that carries it -- and a per-folder cache would miss every one of
    # those. Negatives are cached, failures are not (see _Memo).
    xref = None
    global_lookup = None
    if lookups is not None:
        xref = _Memo(lambda rg_id: lookups.mb_release_group_xref(rg_id))
    # The global-id tier reads the LIBRARY, not an upstream source, so it costs
    # nothing and is safe in a dry run -- unlike the bridge above, which is
    # gated on having lookups at all.
    global_lookup = _Memo(
        lambda column, value: db.find_albums_by_source_id(**{column: value}))

    cached = db.get_scan_signatures(root_key) if incremental else {}
    total = len(artist_dirs)
    if progress is not None:
        progress(0, total)

    fresh_signatures: list = []
    signatures_lock = threading.Lock()
    stats_lock = threading.Lock()
    done = 0

    def _record(key: str, n: int = 1) -> None:
        with stats_lock:
            _bump(stats, key, n)

    def _one_dir(reldir: str) -> None:
        try:
            inv = storage_backend.inventory(reldir)
        except OSError as exc:
            # One unreadable folder is not a failed run. It is not cached
            # either, so the next run retries it.
            _record("artist_dirs_failed")
            with stats_lock:
                degraded.setdefault("inventory_failed", []).append(reldir)
            log.warning("could not read %s: %s", reldir, exc)
            return

        if not inv.albums:
            _record("artist_dirs_empty")
            return

        # The incremental filter runs BEFORE the blocklist check and before
        # any resolution, because an unchanged folder needs neither.
        pending = [a for a in inv.albums
                   if not (incremental and cached.get(a.reldir) == a.signature)]
        skipped = len(inv.albums) - len(pending)
        if skipped:
            _record("albums_skipped_unchanged", skipped)
        if not pending:
            return
        inv = collectioninv.ArtistInventory(
            version=inv.version, reldir=inv.reldir, name=inv.name,
            albums=pending)

        if is_blocked_dir(db, inv.name):
            # A bucket folder is never name-bound: it would latch onto a
            # same-named monitored row and every album under it would read
            # back as not in that artist's discography.
            _record("artist_dirs_blocked")
            hold_as_local(db, inv, dry_run=dry_run)
            with signatures_lock:
                fresh_signatures.extend(
                    (a.reldir, a.signature) for a in inv.albums if a.signature)
            return

        # Cheapest binding first: a folder whose name already names a
        # monitored artist needs no upstream call at all. `_by_name` refuses
        # to guess when several rows share the name -- MusicBrainz genuinely
        # holds distinct artists of one name, and picking one is how a folder
        # latches onto the wrong row.
        artist_ids = _artist_ids_by_name(db, inv.name)

        # Nothing bound by name: ask the identity ladder.
        if tag_first or not artist_ids:
            tag_ids = sorted({tid for a in inv.albums for tid in a.artist_ids})
            resolved = []
            reasons: list = []
            if lookups is not None and (tag_ids or add_artists):
                resolved = resolve_artist_identity(
                    db, lookups, inv.name, tag_ids,
                    reasons=reasons if diagnose else None, stats=stats)
            if reasons:
                with stats_lock:
                    fallback.append((inv.name, sorted(reasons)))
            artist_ids = _existing_artist_ids(db, resolved)
            if not artist_ids and add_artists and resolved and not dry_run:
                artist_ids = _add_resolved(
                    sources_registry, db, resolved, inv,
                    monitor_mode=monitor_mode, stats=stats)

        if not artist_ids:
            _record("artist_dirs_unresolved")
            with stats_lock:
                degraded.setdefault("unresolved", []).append(inv.name)
            return

        matched, pooled = _own_matched_albums(
            db, inv, artist_ids, dry_run=dry_run, stats=stats,
            xref=xref, global_lookup=global_lookup)

        # RETRY-ON-NO-MATCH: only directories that actually matched are
        # cached. A folder that matched nothing is retried next run.
        with signatures_lock:
            fresh_signatures.extend(
                (a.reldir, a.signature) for a in inv.albums
                if a.reldir in matched and a.signature)
        if diagnose:
            # Attribute each no-match to its cause rather than only listing it.
            # "which guard or gap was responsible" is the actionable half, and
            # it is the reason the flag is worth running: a run reporting 400
            # unmatched albums is noise, one reporting "312 digit-mismatch" is
            # a fix.
            for a in inv.albums:
                if a.reldir in matched:
                    continue
                diag = _classify_no_match(a.title, a.year, pooled)
                with stats_lock:
                    unmatched.append(
                        (inv.name, a.title, a.year, diag.reason,
                         diag.closest, round(diag.ratio, 3)))
                    _bump(stats, f"no_match__{diag.reason}")

    # ONE pool for the whole scan, never one per artist. A pool per artist
    # leaks a SQLite connection per thread and exhausts file descriptors --
    # it surfaces as "unable to open database file", which reads like a
    # database fault rather than the resource leak it is.
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for _ in pool.map(_one_dir, artist_dirs):
                done += 1
                if progress is not None:
                    progress(done, total)
    else:
        for reldir in artist_dirs:
            _one_dir(reldir)
            done += 1
            if progress is not None:
                progress(done, total)

    if fresh_signatures and not dry_run:
        db.set_scan_signatures(root_key, fresh_signatures)

    return _summary(stats, degraded, unmatched, fallback, total,
                    dry_run=dry_run)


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
             dry_run: bool) -> dict:
    """The run's outcome, capped so a 600k-track scan cannot render a page
    that has to be scrolled past to reach the numbers.

    Sorted BEFORE truncating, so what survives is the head of a stable order
    rather than whichever threads happened to finish first.
    """
    return {
        "dry_run": dry_run,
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
