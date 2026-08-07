"""referenceset.py - the evidence an artist arrives with, as a wire schema.

A reference set is releases, tracks and tags attributable to an artist by
something that is NOT our own name search (spec section 5.2). Every door into
Seekr carries one; this module says what one looks like on the wire and
scrubs a raw one into that shape.

Pure: no IO, no network, no DB. It decides nothing about identity -- that is
A5's job. Its only opinions are about what counts as *absent*.

The `seekr` CLI builds the same dict shape by hand because it cannot import
this module (it ships standalone, stdlib + requests only). That duplication
is deliberate and is pinned by tests/test_reference_set_contract.py.
"""

from __future__ import annotations

from typing import Any, Optional

SCHEMA_VERSION = 1

#: Values taggers write to mean "there is no label here". Stored as a label
#: they would make every such release agree on catno+label, which is the
#: opposite of a global identifier.
_SENTINEL_LABELS = {
    "", "[no label]", "no label", "not on label", "none", "n/a", "unknown",
    "[none]", "-",
}

_STR_KEYS = ("title", "source", "artist_id", "release_id",
             "release_group_id", "isrc", "barcode", "catalognum", "label")

#: Every MusicBrainz artist this release's OWN credit names, in the tagger's
#: order, of which `artist_id` is the first. P0.6's signal: identity comes
#: from the tag, and a credit naming several artists is a fact about the
#: RELEASE rather than about the row. 9.7% of this collection's albums carry
#: one. Absent for a single-artist credit, so its presence with two or more
#: entries is the whole test.
_LIST_ID_KEYS = ("credited_artist_ids",)

#: A release carrying only a title is not evidence -- a title is what the
#: name search already gives us, and section 0.5 rule 2 forbids evidence
#: downstream of our own name search. Mirrored in the CLI as _EVIDENCE_KEYS.
_EVIDENCE_KEYS = ("artist_id", "release_id", "release_group_id", "isrc",
                  "barcode", "catalognum", "track_titles")


def _clean_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize(raw: Any) -> dict:
    """Scrub one raw release into the wire shape. Never raises.

    Absent beats wrong throughout: a key we cannot trust is dropped rather
    than sent, because A5 treats what arrives as evidence and a sentinel
    laundered into a real value is exactly the kind of agreement that is not
    agreement (spec section 1.4).
    """
    out: dict = {}
    if not isinstance(raw, dict):
        return out

    for key in _LIST_ID_KEYS:
        raw_ids = raw.get(key)
        if isinstance(raw_ids, (list, tuple)):
            ids = [t for t in (_clean_str(v) for v in raw_ids) if t]
            # A single-entry list says nothing a bare `artist_id` does not,
            # and sending it would make "is this a composite credit?" a
            # question about length rather than about presence.
            if len(ids) > 1:
                out[key] = ids

    for key in _STR_KEYS:
        cleaned = _clean_str(raw.get(key))
        if cleaned is not None:
            out[key] = cleaned

    label = out.get("label")
    if label is not None and label.strip().lower() in _SENTINEL_LABELS:
        out.pop("label")

    # A catalogue number is only a key alongside its label, and only inside
    # the namespace that issued its spelling (spec 13.28). Without a label it
    # is noise; the namespace travels as `source`. This runs AFTER the
    # sentinel scrub, so a catno paired only with "[no label]" falls with it.
    if "catalognum" in out and "label" not in out:
        out.pop("catalognum")

    year = raw.get("year")
    try:
        year_int = int(year)
    except (TypeError, ValueError):
        year_int = 0
    if 1900 <= year_int <= 2100:
        out["year"] = year_int

    titles = raw.get("track_titles")
    durations = raw.get("track_durations")
    # NB: the walrus cannot rebind a comprehension's own iteration variable,
    # so the cleaned value needs its own name.
    clean_titles = [
        cleaned for raw_title in titles
        if (cleaned := _clean_str(raw_title))
    ] if isinstance(titles, list) else []
    clean_durations: list[int] = []
    if isinstance(durations, list):
        for value in durations:
            try:
                clean_durations.append(int(round(float(value))))
            except (TypeError, ValueError):
                clean_durations.append(-1)

    # Absence and disagreement are different failures and are treated
    # differently:
    #
    #   no durations at all      -> titles survive alone. They are still weak
    #                               evidence for section 5.7's candidate
    #                               verification even without a duration.
    #   durations that DISAGREE  -> drop both. A count mismatch or a
    #                               zero-length track means the extraction
    #                               itself is untrustworthy, and the bridge
    #                               matches title and duration as a pair, so a
    #                               list that does not line up would silently
    #                               pair a title with the wrong duration.
    durations_supplied = bool(clean_durations)
    durations_usable = (
        durations_supplied
        and len(clean_titles) == len(clean_durations)
        and all(d > 0 for d in clean_durations)
    )
    if clean_titles and durations_usable:
        out["track_titles"] = clean_titles
        out["track_durations"] = clean_durations
    elif clean_titles and not durations_supplied:
        out["track_titles"] = clean_titles

    return out


def is_empty(reference_set: Optional[dict]) -> bool:
    """True when nothing here could identify anyone."""
    if not reference_set:
        return True
    releases = reference_set.get("releases") or []
    return not any(
        any(key in release for key in _EVIDENCE_KEYS)
        for release in releases if isinstance(release, dict)
    )


def build(origin: str, releases: list) -> dict:
    """Assemble a wire-shaped reference set from raw releases."""
    return {
        "version": SCHEMA_VERSION,
        "origin": origin,
        "releases": [n for r in (releases or []) if (n := normalize(r))],
    }
