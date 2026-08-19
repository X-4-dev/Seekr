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

import re
from typing import Any, Optional

SCHEMA_VERSION = 1

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE)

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


#: Keys a tagger may legitimately write several values into, joined. A track
#: really can carry two ISRCs and a release two barcodes. The joined string is
#: NOT an identifier: MusicBrainz answers `/ws/2/isrc/AAA;BBB` with **400**,
#: which `get_json_strict` rightly refuses to read as "not found" and raises
#: for -- and on the identification path that propagates out of
#: `prove_identity`, so the artist gets no verdict at all. **10.8% of this
#: library's ISRC-bearing items carry a joined value** (43,293 of 400,184).
#:
#: Release/group ids are deliberately NOT here: they are UUIDs, so splitting
#: buys nothing and risks mangling an id whose format we do not control.
_MULTI_VALUE_KEYS = ("isrc", "barcode", "catalognum")


def _first_of_multi(value: str) -> Optional[str]:
    """beets' primary value out of a joined tag, or None if there is none.

    **Paired with `_split_multi_value` in the `seekr` CLI and must stay
    equal to it** -- same separators, same precedence, same "first wins".
    The CLI cannot import this module (it ships standalone), so this is the
    second copy of one rule, and the pairing is the whole point: the CLI's
    `_sanitize_release_keys` has claimed to "mirror referenceset.normalize"
    since it was written while being the only one of the two that did this,
    which is how a probe building its reference set from the beets DB rather
    than from the CLI hit the 400 in production code that had "handled" it
    for days.

    ';' first, then '/' as a fallback for taggers that use it -- but never on
    something UUID-shaped, where a '/' cannot be a separator.
    """
    text = (value or "").strip()
    if not text:
        return None
    if ";" in text:
        parts = [p.strip() for p in text.split(";")]
    elif "/" in text and not _UUID_RE.match(text):
        parts = [p.strip() for p in text.split("/")]
    else:
        parts = [text]
    parts = [p for p in parts if p]
    return parts[0] if parts else None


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

    # A joined multi-value tag is not an identifier. Runs BEFORE the sentinel
    # and catno+label rules below, so those see the single value they were
    # written to judge rather than the joined string.
    for key in _MULTI_VALUE_KEYS:
        if key in out:
            first = _first_of_multi(out[key])
            if first is None:
                out.pop(key)
            else:
                out[key] = first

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
