"""artistsplit.py — sorting one row's albums by which artist they belong to.

The mirror of artistmerge.py. That module describes what merging two rows does;
this one describes what moving part of one row's catalogue to another row does,
which is the remedy for the shape left behind when a name-resolved
cross-reference id attaches a namesake's entity to a row and the next sync
pulls that namesake's discography onto it.

WHICH rows hold two artists is not decided here, and is no longer decided
anywhere in Seekr. Until B5 of the provenance work, every sync compared the
per-source release lists it had just fetched and recorded a finding when two of
them shared no title. That was a heuristic comparing one Seekr row's sources to
each other to decide identity, which §0.5 rule 6 of
`docs/superpowers/specs/2026-08-02-collection-provenance-design.md` forbids; it
flagged 1,246 of 18,235 artists over its lifetime and not one was ever
adjudicated. What survives is the half that carries out a decision an operator
has already made from evidence.

Pure — it only shapes dicts — so the UI and the tests share one definition of
what a split moves. The mutation lives in db.Database.split_artist.
"""

from __future__ import annotations

from typing import Mapping, Sequence, Set

# Which album cross-reference column each source stamps its releases with.
SOURCE_OF_COLUMN = {
    "mb_release_group_id": "musicbrainz",
    "deezer_album_id": "deezer",
    "discogs_master_id": "discogs",
    # Standalone Discogs releases carry no master id, so without this a
    # split would read them as carrying no source and leave them behind.
    "discogs_release_id": "discogs",
}

# Which artists column carries each source's artist-level id.
XREF_OF_SOURCE = {
    "musicbrainz": "mb_id",
    "deezer": "deezer_id",
    "discogs": "discogs_id",
}


def propose_split(
    albums: Sequence[Mapping],
    move_sources: Set[str],
) -> dict:
    """Sort a row's albums by which side's ids they carry.

    Returns {"move": [...], "stay": [...], "unsettled": [...]}, each a list of
    the album mappings passed in. An album in `unsettled` carries ids from both
    sides — `upsert_albums` merged two sources' releases onto one row — so the
    evidence cannot say which artist it belongs to. Those STAY with the source
    row and are surfaced separately: keeping a release is recoverable, moving
    the wrong one silently is not. Each carries a "carries" key naming the
    sources involved, so the page can show why it could not be settled.
    """
    out: dict = {"move": [], "stay": [], "unsettled": []}
    for album in albums:
        carried = {
            source for column, source in SOURCE_OF_COLUMN.items()
            if album.get(column) is not None
        }
        moving = carried & set(move_sources)
        staying = carried - set(move_sources)
        if moving and staying:
            entry = dict(album)
            entry["carries"] = sorted(carried)
            out["unsettled"].append(entry)
        elif moving:
            out["move"].append(album)
        else:
            out["stay"].append(album)
    return out
