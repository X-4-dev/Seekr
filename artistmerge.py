"""artistmerge.py - deciding which same-named artist rows are one artist.

One real artist can occupy several rows in `artists`. The two name-resolution
paths in sync.py can each attach a cross-reference id belonging to a namesake:
`sync.py`'s bare `musicbrainz.resolve_artist` call has no distinctness guard at
all, and `_resolve_distinct` can only refuse an id that some existing row
already contradicts — so whichever row is created first takes the ids
unopposed. Both leave one artist split across two rows with overlapping
catalogues.

The album dedup in db.py cannot close these. Its proof is an identical
normalized tracklist, and cross-source tracklists usually are not identical:
Deezer folds featured credits into track titles where MusicBrainz does not, so
the same release differs by a word. That proof is right for merging *releases*
and is deliberately left alone; merging *rows* is authorised by the operator
instead.

This module is pure — it only shapes dicts — so the UI, the tests, and any
later automatic tier share one definition of the rule. The mutation lives in
db.Database.merge_artists.
"""

from __future__ import annotations

from typing import Mapping, Optional, Sequence

# The cross-reference columns a merge can carry over. `source_artist_id` is not
# one: it is the row's anchor and moves only when the anchor's own id changes.
XREF_COLUMNS = ("mb_id", "deezer_id", "discogs_id")

# Which cross-reference column each anchor source's `source_artist_id` mirrors.
ANCHOR_COLUMN = {
    "musicbrainz": "mb_id",
    "deezer": "deezer_id",
    "discogs": "discogs_id",
}

# Bucket order for display: the buckets worth acting on come first.
_BUCKET_RANK = {"likely": 0, "possible": 1, "unlikely": 2}


def has_side_xrefs(row: Mapping) -> bool:
    """Whether a row carries a Deezer or Discogs id.

    `mb_id` is deliberately excluded: nearly every row has one, so it cannot
    discriminate. The Deezer/Discogs ids are the ones a *name* search attaches,
    which is why their presence on exactly one row of a pair is the fingerprint
    of a mis-resolved cross-ref.
    """
    return any(row.get(col) for col in ("deezer_id", "discogs_id"))


def classify(rows: Sequence[Mapping], shared_titles: Sequence[str]) -> str:
    """Bucket a same-named group by how likely it is to be one artist.

    - "likely": catalogues overlap AND exactly one row carries side cross-refs.
      In the operator's library 61 of the 73 overlapping groups have this shape.
    - "possible": catalogues overlap in some other shape.
    - "unlikely": no shared release titles at all. Usually genuinely different
      artists — MusicBrainz holds many distinct entities of the same name.
    """
    if not shared_titles:
        return "unlikely"
    if sum(1 for r in rows if has_side_xrefs(r)) == 1:
        return "likely"
    return "possible"


def default_survivor(rows: Sequence[Mapping]) -> int:
    """Which row a merge should keep by default: the one holding the artist's
    catalogue, oldest row breaking the tie.

    Same rule as db._choose_survivor_keeping_catalogue, and for the same reason
    — the tie-break keeps the default from depending on which twin was clicked.
    """
    return min(
        rows, key=lambda r: (-(r.get("album_count") or 0), -has_side_xrefs(r), r["id"]),
    )["id"]


def build_candidates(
    rows: Sequence[Mapping],
    shared_by_name: Mapping[str, Sequence[str]],
) -> list[dict]:
    """Group artist rows into same-name candidates, most actionable first.

    `shared_by_name` maps a normalized_name to the normalized album titles more
    than one row in that group holds. A name held by a single row is not a
    candidate and is dropped.
    """
    groups: dict[str, list[Mapping]] = {}
    for row in rows:
        key = (row.get("normalized_name") or "").strip()
        if not key:
            continue
        groups.setdefault(key, []).append(row)

    out: list[dict] = []
    for key, members in groups.items():
        if len(members) < 2:
            continue
        members = sorted(members, key=lambda r: r["id"])
        shared = list(shared_by_name.get(key) or ())
        out.append({
            "normalized_name": key,
            "name": members[0]["name"],
            "rows": members,
            "shared_titles": shared,
            "bucket": classify(members, shared),
            "default_survivor": default_survivor(members),
        })
    out.sort(key=lambda c: (
        _BUCKET_RANK[c["bucket"]], -len(c["shared_titles"]), c["name"].lower(),
    ))
    return out
