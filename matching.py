"""
matching.py - Shared title normalization and album matching.

Used by:
  - db.py for canonical normalized_title storage
  - the inline `import-collection` and `scan` importers in the `seekr`
    CLI, and mark_owned.py, for filesystem matching
  - sources/*.py for resolving local albums to remote records
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Optional, TypeVar

_PUNCT_RE = re.compile(r"[^\w\s]")
_WHITESPACE_RE = re.compile(r"\s+")
_GENRE_SEP_RE = re.compile(r"[-/_]+")
YEAR_DIR_RE = re.compile(r"^(.*?)\s*\((\d{4})\)\s*$")

# Discogs disambiguates same-named artists with a trailing numeric suffix in
# parentheses ("Dubstar (2)"). We keep that suffix in the DB so the library
# can tell the two artists apart, but strip it when serving the name to API
# consumers that search external services by it (the bare "(2)" is a Discogs
# artifact those services don't know about, so it causes search misses).
_DISAMBIG_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$")

YEAR_TOLERANCE = 1  # ±1 year — reissues, vinyl/CD release date drift, etc.

# Ligatures and special characters that NFKD doesn't decompose. These need
# explicit folding so e.g. "Mötley Crüe" ↔ "Motley Crue" and
# "Ágætis byrjun" ↔ "Agaetis byrjun" can match.
_LIGATURE_MAP = str.maketrans({
    "æ": "ae", "Æ": "ae",
    "œ": "oe", "Œ": "oe",
    "ß": "ss",
    "ø": "o",  "Ø": "o",
    "đ": "d",  "Đ": "d",
    "ð": "d",  "Ð": "d",
    "ł": "l",  "Ł": "l",
    "þ": "th", "Þ": "th",
    "ı": "i",
})


def normalize_title(value: str) -> str:
    """
    Canonical normalization for matching.

    Pipeline: ligature folding -> NFKD decompose -> strip combining marks
    (accent folding) -> casefold -> strip underscores and punctuation ->
    collapse whitespace.

    "Café Tacuba" and "Cafe Tacuba" both normalize to "cafe tacuba".
    "Ágætis byrjun" and "Agaetis byrjun" both normalize to "agaetis byrjun".

    Underscores are stripped (not converted to spaces) because filesystem
    samitization replaces illegal characters like ':', '/', '>', '<', '*'
    with '_' — characters that the original normalizer strips with no
    replacement. So "4_00 AM" (filename) and "4:00 AM" (canonical title)
    both need to collapse to "400 am" for matching.
    """
    value = value.translate(_LIGATURE_MAP)
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold()
    # Strip underscores BEFORE punctuation so they vanish rather than
    # leaving a stray space behind. `\w` matches underscore so the
    # punctuation regex below wouldn't catch them.
    value = value.replace("_", "")
    value = _PUNCT_RE.sub("", value)
    value = _WHITESPACE_RE.sub(" ", value).strip()
    return value


def strip_disambiguation(name: str) -> str:
    """Remove a Discogs-style numeric disambiguation suffix from an artist
    name, e.g. "Dubstar (2)" -> "Dubstar". Names without such a suffix are
    returned unchanged.

    Only a trailing parenthesized integer is removed, so real names that
    happen to contain parentheses (e.g. "Godspeed You! Black Emperor") are
    left intact. The suffix is retained in the DB for disambiguation; this is
    applied at the API boundary where the name is consumed for searching.
    """
    if not name:
        return name
    return _DISAMBIG_SUFFIX_RE.sub("", name)


def normalize_genre(value: str) -> str:
    """
    Canonical normalization for genre dedup.

    Lighter than normalize_title: it folds accents/ligatures and case, then
    unifies the separators genres vary on so spelling variants collapse to a
    single key. '&' becomes 'and', and '-', '/', '_' become spaces *before*
    other punctuation is stripped, so:

        "Hip-Hop", "Hip Hop", "hip_hop"        -> "hip hop"
        "Drum & Bass", "Drum and Bass"         -> "drum and bass"
        "Rock/Pop"                             -> "rock pop"

    Returns "" for input that normalizes to nothing (empty / punctuation
    only), which callers treat as "no genre".
    """
    value = value.translate(_LIGATURE_MAP)
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold()
    value = value.replace("&", " and ")
    # Unify separator punctuation to spaces before the catch-all strip below,
    # so "hip-hop" folds to "hip hop" rather than "hiphop".
    value = _GENRE_SEP_RE.sub(" ", value)
    value = _PUNCT_RE.sub("", value)
    value = _WHITESPACE_RE.sub(" ", value).strip()
    return value


T = TypeVar("T", bound=dict)


def find_matching_album(
    local_title: str,
    local_year: Optional[int],
    candidates: Iterable[T],
    title_key: str = "title",
    year_key: str = "year",
) -> Optional[T]:
    """
    Match a local album against a list of remote candidates.

    Strategy (deterministic, in priority order):
      1. Exact normalized-title match with year within tolerance
      2. Exact normalized-title match (year ignored)
      3. Substring match (shortest title wins — most specific)

    Ties within each tier are broken by earliest year, then by title length.

    A title that normalizes to nothing (pure punctuation/symbols, e.g. "!!!")
    is unmatchable: an empty needle is a substring of everything, so it would
    "match" an arbitrary candidate. Such local titles return None, and such
    candidates are skipped.
    """
    local_norm = normalize_title(local_title)
    if not local_norm:
        return None

    exact_year: list[T] = []
    exact_title: list[T] = []
    substring: list[T] = []

    for candidate in candidates:
        title = candidate.get(title_key)
        if not title:
            continue

        remote_norm = normalize_title(title)
        if not remote_norm:
            continue

        if remote_norm == local_norm:
            exact_title.append(candidate)
            remote_year = candidate.get(year_key)
            if (
                local_year
                and remote_year
                and abs(int(remote_year) - int(local_year)) <= YEAR_TOLERANCE
            ):
                exact_year.append(candidate)
        elif local_norm in remote_norm or remote_norm in local_norm:
            substring.append(candidate)

    if exact_year:
        return min(exact_year, key=lambda c: (c.get(year_key) or 9999))

    if exact_title:
        return min(exact_title, key=lambda c: (c.get(year_key) or 9999))

    if substring:
        return min(substring, key=lambda c: len(c.get(title_key, "")))

    return None
