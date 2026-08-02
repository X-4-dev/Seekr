"""artistsplit.py — deciding that ONE row holds TWO artists, and what moves.

The mirror of artistmerge.py. That module answers "are these two rows one
artist"; this one answers "is this one row two artists", which is the shape
left behind when a name-resolved cross-reference id attaches a namesake's
entity to a row and the next sync pulls that namesake's discography onto it.

The evidence is free and better than anything reconstructible afterwards.
`sync_artist` fetches one release list per cross-reference id and then flattens
them into a single artist via `upsert_albums`, which COALESCEs every source's
id onto one row — so after the fact "MusicBrainz returned this" and "both
returned this" are no longer distinguishable, and a later change of `mb_id`
erases which entity a stored release group came from. Compared *before* the
flatten, the lists are exact.

Pure — it only shapes dicts — so the UI, the tests and any later tier share one
definition of the rule. The mutation lives in db.Database.split_artist.
"""

from __future__ import annotations

from typing import Mapping, Optional, Sequence, Set

from artistresolve import CATALOGUE_FLOOR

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


def catalogue_disagreement(
    catalogues: Mapping[str, Mapping],
) -> Optional[dict]:
    """Two sources that both returned a real catalogue and share NO title.

    `catalogues` maps source name to {"xref": id, "titles": set[str]} — the
    normalized release titles that source returned for this row's id.

    Returns a finding dict, or None when there is nothing to report.

    ONLY zero overlap counts, deliberately. Partial overlap is the signature of
    one artist seen through two catalogues: Deezer folds featured credits into
    titles and MusicBrainz expands a single into original/instrumental/remix,
    so a genuinely shared release often fails to match by a word — which is the
    documented reason the tracklist dedup cannot close these groups. A "few
    shared titles" threshold would fire on real artists, unattended, at the
    scale of a whole library. Two different artists share nothing.

    Both sides must clear CATALOGUE_FLOOR so a one-single fragment is not
    mistaken for a rival catalogue.
    """
    real = {
        source: cat for source, cat in catalogues.items()
        if len(cat.get("titles") or ()) >= CATALOGUE_FLOOR
    }
    if len(real) < 2:
        return None

    best: Optional[dict] = None
    names = sorted(real)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            titles_a = real[a]["titles"]
            titles_b = real[b]["titles"]
            if titles_a & titles_b:
                continue
            finding = {
                "sources": (a, b),
                "xrefs": {a: real[a]["xref"], b: real[b]["xref"]},
                "counts": {a: len(titles_a), b: len(titles_b)},
                "shared": 0,
            }
            # With three sources several pairs can be disjoint; report the one
            # with the most releases behind it, since that is the split the
            # operator most needs to see.
            if best is None or (
                sum(finding["counts"].values()) > sum(best["counts"].values())
            ):
                best = finding
    return best


def signature(finding: Mapping) -> str:
    """A stable key for the id pair a finding is about.

    Used to decide whether an operator's dismissal still applies: if either
    id changes, the row is a different question and the dismissal lapses.
    """
    a, b = finding["sources"]
    return f"{a}:{finding['xrefs'][a]}|{b}:{finding['xrefs'][b]}"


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
