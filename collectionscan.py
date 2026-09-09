"""collectionscan.py - deciding what the collection means, server-side.

The half of the old `seekr scan` that needs the database rather than the files.
It takes `collectioninv.ArtistInventory` objects from whichever storage backend
is configured — it never learns which — and decides: is this folder a bucket,
which artist is it, which album row does each directory match, and what should
be marked owned.

It imports `matching.py` DIRECTLY. That is the point of the whole exercise: the
CLI hand-copied nine of its functions and eight had drifted, so the scan matched
albums with a substantially older matcher than the rest of the server used, and
two green test suites each validated their own copy while nothing compared them.

It calls `db` writers in-process rather than POSTing to the server it is part
of. The endpoints stay for external callers; the scan simply stops taking the
HTTP hop the CLI was forced into — and with that hop go the timeout recovery,
the cross-reference caches and the 409-idempotency dance that existed only to
survive it.
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

import collectioninv
from matching import find_matching_album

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
