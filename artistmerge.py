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

from typing import Iterable, Mapping, Optional, Sequence

# The cross-reference columns a merge can carry over. `source_artist_id` is not
# one: it is the row's anchor and moves only when the anchor's own id changes.
XREF_COLUMNS = ("mb_id", "deezer_id", "discogs_id")

# Which cross-reference column each anchor source's `source_artist_id` mirrors.
ANCHOR_COLUMN = {
    "musicbrainz": "mb_id",
    "deezer": "deezer_id",
    "discogs": "discogs_id",
}

# Bucket order for display: the buckets worth acting on come first. A merge, if
# the group holds one, is in `undetermined`, so it outranks the bucket whose
# whole message is "leave these alone".
_BUCKET_RANK = {"contaminated": 0, "undetermined": 1, "distinct": 2}

# Tracklist containment at which two same-titled releases are the same record.
# Not 1.0: sources disagree about bonus tracks, and a deluxe edition of a
# record is still that record.
SAME_RELEASE = 0.7
# One agreement is only evidence if the release has some depth — two different
# artists can each have a single whose only track shares the release title.
MIN_DEEP_TRACKS = 3
# ...but that reasoning is about ONE match, and it does not survive being
# applied repeatedly. Enough shallow agreements are proof on their own: nine
# one-track singles matching track for track is not a coincidence. Gating each
# pair on MIN_DEEP_TRACKS instead of gating the aggregate is what hid the
# clearest duplicate in the operator's library behind "no overlap".
MIN_SHALLOW_AGREEMENTS = 3


def release_depth(
    tracks_a: Sequence[str] | set, tracks_b: Sequence[str] | set,
) -> Optional[int]:
    """How deep the agreement between two tracklists for one shared title is,
    or None when they are not the same release.

    The depth is the shorter tracklist's length, which is both the denominator
    the containment is measured against and the weight the agreement carries.
    """
    a, b = set(tracks_a), set(tracks_b)
    if not a or not b:
        # Absence of evidence. Treating a missing tracklist as a match would
        # confirm every title collision in the library.
        return None
    depth = min(len(a), len(b))
    if len(a & b) / depth < SAME_RELEASE:
        return None
    return depth


def overlap_confirmed(depths: Iterable[int]) -> bool:
    """Whether a group's agreeing shared releases amount to proof that the two
    rows hold the same records — one deep agreement, or several shallow ones.
    """
    depths = list(depths)
    return (any(d >= MIN_DEEP_TRACKS for d in depths)
            or len(depths) >= MIN_SHALLOW_AGREEMENTS)


def classify(
    shared_titles: Sequence[str], agreement_depths: Iterable[int] = (),
) -> str:
    """Bucket a same-named group by what its catalogues say.

    The rule is the inverse of the one that shipped, and the inversion is the
    point. Overlap between two same-named rows is the signature of
    *contamination* — one row absorbed part of the other's catalogue through a
    cross-reference id resolved onto a namesake — so it is evidence against
    merging, not for it. A genuine duplicate has no overlap at all, because two
    rows for one artist divide a catalogue rather than duplicate it.

    - "contaminated": shared releases agree track for track. One row is holding
      records that belong to the other. This wants a split, not a merge.
    - "distinct": titles collide but the releases behind them differ. Two
      artists who happen to share a name and a record title.
    - "undetermined": the catalogues are disjoint. Usually two namesakes, but
      this is also the only shape a real duplicate can have, and nothing
      available at page-render time separates them — that takes the
      MusicBrainz identity check the preview already performs.
    """
    if overlap_confirmed(agreement_depths):
        return "contaminated"
    if shared_titles:
        return "distinct"
    return "undetermined"


def default_survivor(rows: Sequence[Mapping]) -> int:
    """Which row a merge should keep by default: the one holding the artist's
    catalogue, oldest row breaking the tie.

    Same rule as db._choose_survivor_keeping_catalogue, and for the same reason
    — the tie-break keeps the default from depending on which twin was clicked.
    """
    return min(
        rows, key=lambda r: (-(r.get("album_count") or 0), r["id"]),
    )["id"]


def build_candidates(
    rows: Sequence[Mapping],
    shared_by_name: Mapping[str, Sequence[str]],
    depths_by_name: Mapping[str, Sequence[int]],
) -> list[dict]:
    """Group artist rows into same-name candidates, most actionable first.

    `shared_by_name` maps a normalized_name to the normalized album titles more
    than one row in that group holds. A name held by a single row is not a
    candidate and is dropped.

    `depths_by_name` maps the same key to one `release_depth` per shared title
    whose tracklists actually agree — the evidence classify() reads. A title
    collision alone says nothing; two artists share a name *and* a record title
    often enough that the shipped rule mistook it for a duplicate 60 times.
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
        depths = list(depths_by_name.get(key) or ())
        out.append({
            "normalized_name": key,
            "name": members[0]["name"],
            "rows": members,
            "shared_titles": shared,
            "confirmed_releases": len(depths),
            "bucket": classify(shared, depths),
            "default_survivor": default_survivor(members),
        })
    out.sort(key=lambda c: (
        _BUCKET_RANK[c["bucket"]], -len(c["shared_titles"]), c["name"].lower(),
    ))
    return out


# Most permissive first — a merge should never narrow what the operator was
# already monitoring, the same reasoning as _merge_album_group OR-ing the
# album flags.
_MONITOR_RANK = {"all": 0, "selected": 1, "none": 2}


def merged_monitor_mode(rows: Sequence[Mapping]) -> str:
    return min(
        (r.get("monitor_mode") or "none" for r in rows),
        key=lambda m: _MONITOR_RANK.get(m, 3),
    )


def build_plan(
    survivor: Mapping,
    victims: Sequence[Mapping],
    survivor_albums: Sequence[Mapping],
    alias_titles: Mapping[str, int],
    victim_albums: Sequence[Mapping],
    keep_ids: Mapping[str, object],
) -> dict:
    """Work out exactly what merging `victims` into `survivor` will do.

    Pure: it reads dicts and returns a description. db.merge_artists executes
    the result, and the preview renders it — one code path, so the plan shown
    is the plan performed.

    `alias_titles` maps the survivor's existing album_aliases normalized titles
    to the album id each redirects to. They participate in collision detection
    because an alias means the survivor already answers that title; a victim
    album matching one must fold into the aliased album rather than land as a
    new row and re-create the duplicate the alias exists to prevent.
    """
    if not victims:
        raise ValueError("a merge needs at least one victim row")
    victim_ids = {v["id"] for v in victims}
    if survivor["id"] in victim_ids:
        raise ValueError(
            f"artist {survivor['id']} cannot be both survivor and victim")

    by_id = {a["id"]: a for a in survivor_albums}
    title_map = {a["normalized_title"]: a["id"] for a in survivor_albums}
    for norm, album_id in alias_titles.items():
        title_map.setdefault(norm, album_id)

    moves: list[dict] = []
    collisions: list[dict] = []
    warnings: list[str] = []

    # (artist_id, id) ascending: stable, so a preview and the merge that
    # follows it walk the albums in the same order and produce the same plan.
    for album in sorted(victim_albums, key=lambda a: (a["artist_id"], a["id"])):
        norm = album["normalized_title"]
        target = title_map.get(norm)
        if target is None:
            # Claim the title, so a later victim holding it collides with this
            # album rather than violating UNIQUE(artist_id, normalized_title).
            title_map[norm] = album["id"]
            by_id[album["id"]] = album
            moves.append({
                "album_id": album["id"],
                "title": album["title"],
                "from_artist": album["artist_id"],
            })
            continue
        collisions.append({
            "survivor_album_id": target,
            "victim_album_id": album["id"],
            "title": album["title"],
            "normalized_title": norm,
            "from_artist": album["artist_id"],
        })
        kept = by_id.get(target) or {}
        if (kept.get("owned") and album.get("owned")
                and kept.get("path") and album.get("path")
                and kept["path"] != album["path"]):
            # Not a refusal: the operator has confirmed one artist, and
            # _merge_album_group keeps a single path. Surfaced so the choice is
            # visible rather than silent.
            warnings.append(
                f"{album['title']!r} is owned on two paths — "
                f"{kept['path']!r} is kept, {album['path']!r} is dropped"
            )

    ids = {
        col: (keep_ids[col] if col in keep_ids else survivor.get(col))
        for col in XREF_COLUMNS
    }

    # When the surviving row's own anchor id changes, source_artist_id must
    # follow it. Otherwise UNIQUE(source, source_artist_id) still points the old
    # id at this row, and a later add_artist for it would be handed a row that
    # no longer claims to be that artist.
    anchor_col = ANCHOR_COLUMN.get(survivor.get("source") or "")
    source_artist_id = None
    if anchor_col and ids[anchor_col] is not None:
        candidate = str(ids[anchor_col])
        if candidate != str(survivor.get("source_artist_id") or ""):
            source_artist_id = candidate

    return {
        "survivor": dict(survivor),
        "victims": [dict(v) for v in victims],
        "moves": moves,
        "collisions": collisions,
        "ids": ids,
        "source_artist_id": source_artist_id,
        "monitor_mode": merged_monitor_mode([survivor, *victims]),
        "warnings": warnings,
    }
