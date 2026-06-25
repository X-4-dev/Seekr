"""dedupe.py - identify albums that are the same release under different titles.

The cross-source upsert in db.upsert_albums dedups albums only on an exact
``normalized_title`` match (the UNIQUE(artist_id, normalized_title) key). When
two sources spell the same release differently — "Splitting The Atom" vs
"Splitting The Atom EP", "The Wolf & The King" vs "The Wolf and the King" — they
land as two rows. This module decides, *after tracks are known*, when two such
rows are the same release and may be merged.

The rule, deliberately conservative, requires BOTH:

  1. **Identical tracklist.** The ordered sequence of normalized track titles is
     byte-identical. This is the strong signal — a real EP and its parent album
     that merely share a title prefix have different tracklists and never merge.

  2. **Title match via matching.find_matching_album.** The same six-tier matcher
     the importers use (substring, EP/LP noise tokens, roman numerals, fuzzy …).
     Identical tracklists alone are *not* enough: a single's "(Hook)" and
     "(Verse)" edits, or two unrelated one-track snippets, can collide on a
     trivial tracklist. The title gate rejects those — verified against real DB
     pairs in tests/test_dedupe.py.

The actual DB mutation (choosing the survivor, absorbing flags/source-ids/
genres, recording title aliases, deleting victims) lives in db.Database; this
module is pure so both the live sync hook and the one-time cleanup script share
one definition of "same release".
"""

from __future__ import annotations

from typing import Mapping, Sequence

from matching import find_matching_album, normalize_title

# An album record for dedup purposes is any mapping with at least:
#   id, title, normalized_title, source_priority, owned, monitored, wanted,
#   monitor_override, path
# plus a "tracks" key holding its ordered track dicts (medium_number,
# position, title). The cleanup script and db.Database both build these.
Album = Mapping


def track_signature(tracks: Sequence[Mapping]) -> tuple[str, ...]:
    """Canonical, hashable signature of a tracklist: the normalized track
    titles in (medium_number, position) order.

    Numeric positions themselves are deliberately excluded — sources number
    inconsistently (1-indexed vs 0, gaps, per-medium vs absolute), so only the
    *order* and the *titles* are compared. Returns an empty tuple for a
    tracklist that carries no usable title (every track normalizes away, e.g.
    "!!!"), which callers treat as unmatchable rather than letting two such
    albums collide on an all-empty signature.
    """
    ordered = sorted(
        tracks,
        key=lambda t: (t.get("medium_number") or 0, t.get("position") or 0),
    )
    sig = tuple(normalize_title(t.get("title") or "") for t in ordered)
    if not any(sig):
        return ()
    return sig


def titles_match(title_a: str, title_b: str) -> bool:
    """Whether two album titles match under the shared six-tier matcher.

    Symmetric: find_matching_album is biased by which side is the "local"
    needle (substring/fuzzy ordering), so a match in *either* direction counts.
    """
    if find_matching_album(title_a, None, [{"title": title_b}]) is not None:
        return True
    return find_matching_album(title_b, None, [{"title": title_a}]) is not None


def find_duplicate_groups(albums: Sequence[Album]) -> list[list[Album]]:
    """Cluster one artist's albums into groups that are the same release.

    `albums` must each carry a "tracks" sequence. Albums without a usable
    tracklist signature are ignored (their tracks aren't synced yet, or are
    untitled) — dedup only ever acts on confirmed-identical tracklists.

    Returns a list of clusters, each with >= 2 albums. Within a cluster every
    album shares one tracklist signature AND title-matches at least one other
    member; clusters are built by union-find over the pairwise title gate so a
    chain like A~B, B~C groups {A,B,C} even if A and C don't directly match.
    """
    # Bucket by identical tracklist first — only same-signature albums can ever
    # merge, and this keeps the O(n^2) title comparison scoped to each bucket.
    by_sig: dict[tuple[str, ...], list[Album]] = {}
    for album in albums:
        sig = track_signature(album.get("tracks") or ())
        if not sig:
            continue
        by_sig.setdefault(sig, []).append(album)

    groups: list[list[Album]] = []
    for bucket in by_sig.values():
        if len(bucket) < 2:
            continue
        groups.extend(_cluster_by_title(bucket))
    return groups


def _cluster_by_title(bucket: Sequence[Album]) -> list[list[Album]]:
    """Union-find clustering of same-signature albums by the title gate."""
    n = len(bucket)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[ri] = rj

    for i in range(n):
        for j in range(i + 1, n):
            if titles_match(bucket[i]["title"], bucket[j]["title"]):
                union(i, j)

    clusters: dict[int, list[Album]] = {}
    for i in range(n):
        clusters.setdefault(find(i), []).append(bucket[i])
    return [c for c in clusters.values() if len(c) >= 2]


def choose_survivor(group: Sequence[Album]) -> Album:
    """Pick the album to keep from a duplicate cluster.

    Ownership dominates: an owned row is the one mapped to files on disk (it
    carries `path`), so destroying it would orphan the library link. After that,
    prefer the higher-priority source (lower source_priority number), then the
    oldest row (lowest id) for stability.
    """
    return min(
        group,
        key=lambda a: (
            0 if a.get("owned") else 1,
            a.get("source_priority", 1_000_000),
            a.get("id", 1_000_000),
        ),
    )


def owned_conflict(group: Sequence[Album]) -> bool:
    """True if >1 album in the cluster is owned with a distinct on-disk path.

    Two owned rows mean the user genuinely has the release filed twice on disk;
    merging would drop one path reference. Such clusters are left untouched for
    manual resolution rather than silently collapsed.
    """
    paths = {
        a.get("path") for a in group if a.get("owned") and a.get("path")
    }
    return len(paths) > 1
