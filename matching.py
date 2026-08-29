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
from difflib import SequenceMatcher
from typing import Iterable, Optional, TypeVar

_PUNCT_RE = re.compile(r"[^\w\s]")
_WHITESPACE_RE = re.compile(r"\s+")
_GENRE_SEP_RE = re.compile(r"[-/_]+")
_DIGIT_RUN_RE = re.compile(r"\d+")
YEAR_DIR_RE = re.compile(r"^(.*?)\s*\((\d{4})\)\s*$")

# Tier 6 (fuzzy) thresholds. A character-similarity ratio this high on a
# title at least this long is, within a single artist's discography, almost
# always a typo/spelling variant of the same release ("Farewell Andromedia"
# vs "Farewell Andromeda"). The digit guard (see _digit_multiset) keeps it
# from collapsing numbered siblings like "Vol 1" vs "Vol 2".
FUZZY_RATIO = 0.85
MIN_FUZZY_LEN = 8

# Numbers written as anything other than digits, mapped to digits and applied
# symmetrically to both titles ("Step I" ↔ "Step 1", "Volume One" ↔ "Volume 1").
#
# This is load-bearing for the fuzzy tier, not a convenience. That tier's only
# protection against collapsing numbered siblings is _digit_multiset, which sees
# DIGITS — so a sibling numbered in words or in a roman numeral outside this map
# arrives with an empty multiset on both sides and is waved through on character
# ratio alone. Measured on a real library: 4,216 sibling pairs were mutually
# fuzzy-matchable that way ("Biophilia Remixes, Part Five" ↔ "… Part Seven",
# ratio 0.909), and folding them also joined 619 groups that were one release
# written both ways ("Anjunabeats, Volume One" ↔ "Anjunabeats Volume 1").
#
# Roman numerals are listed explicitly rather than parsed: a general parser
# reads common English words as numerals ("MIX" = 1009), and album titles are
# full of them.
_NUMBER_MAP = {
    "i": "1", "ii": "2", "iii": "3", "iv": "4",
    "v": "5", "vi": "6", "vii": "7", "viii": "8",
    "ix": "9", "x": "10", "xi": "11", "xii": "12",
    "xiii": "13", "xiv": "14", "xv": "15", "xvi": "16",
    "xvii": "17", "xviii": "18", "xix": "19", "xx": "20",
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
    "eleven": "11", "twelve": "12", "thirteen": "13", "fourteen": "14",
    "fifteen": "15", "sixteen": "16", "seventeen": "17", "eighteen": "18",
    "nineteen": "19", "twenty": "20",
}

# Words that taggers and Discogs add/omit inconsistently around part numbers.
# Titles differing only in these tokens are treated as the same release.
_NOISE_TOKENS = frozenset({
    "part", "pt", "vol", "volume", "chapter",
    "act", "side", "disc", "disk", "ep", "lp",
})

# Tokens too generic to identify a release on their own. `_NOISE_TOKENS` covers
# the format words taggers append ("EP", "LP", "Vol"); the rest are the English
# function words a title can collapse to once punctuation is stripped — note
# normalize_title rewrites "&" to "and", so a decorative "... & ..." becomes
# exactly "and".
_UNSPECIFIC_TOKENS = _NOISE_TOKENS | {
    "a", "an", "the", "and", "or", "of", "to", "in", "on", "no",
}

# The subset of _NOISE_TOKENS that are two spellings of ONE word rather than two
# different things. "ep"/"lp" name different formats and "side"/"act"/"chapter"
# different divisions, so substituting one for another stays refused — that is
# what _noise_token_equivalent's subsequence rule is for. But "Vol. 2" and
# "Volume 2" are the same words, and refusing that substitution costs real
# matches: tier 4 rejects it, tier 5 can't (the letters differ) and tier 6 only
# rescues titles that reach MIN_FUZZY_LEN, so a short "Vol. 2" never bound to
# "Volume Two" at all. Measured on a real library: 29 within-artist pairs, 11 of
# them with byte-identical tracklists that dedup should have merged.
#
# Applied in tier 4 only. Tier 6 keeps comparing the raw folded strings, so its
# similarity ratio and MIN_FUZZY_LEN cutoff are untouched.
_UNIT_ABBREV = {"pt": "part", "vol": "volume", "disk": "disc"}


def _fold_units(tokens: list[str]) -> list[str]:
    """Canonicalise abbreviated unit words ("pt" -> "part"). Every canonical
    form is itself a noise token, so noise-set membership is unaffected."""
    return [_UNIT_ABBREV.get(tok, tok) for tok in tokens]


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
    (accent folding) -> casefold -> '&' to 'and' -> strip underscores and
    punctuation -> collapse whitespace.

    "Café Tacuba" and "Cafe Tacuba" both normalize to "cafe tacuba".
    "Ágætis byrjun" and "Agaetis byrjun" both normalize to "agaetis byrjun".
    "Alpha & Omega" and "Alpha and Omega" both normalize to "alpha and omega".

    '&' becomes 'and' (not stripped) so the two spellings of the same title
    match — the same fold normalize_genre applies. Underscores are stripped
    (not converted to spaces) because filesystem sanitization replaces illegal
    characters like ':', '/', '>', '<', '*' with '_' — characters that the
    original normalizer strips with no replacement. So "4_00 AM" (filename) and
    "4:00 AM" (canonical title) both need to collapse to "400 am" for matching.
    """
    value = value.translate(_LIGATURE_MAP)
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold()
    value = value.replace("&", " and ")
    # Strip underscores BEFORE punctuation so they vanish rather than
    # leaving a stray space behind. `\w` matches underscore so the
    # punctuation regex below wouldn't catch them.
    value = value.replace("_", "")
    value = _PUNCT_RE.sub("", value)
    value = _WHITESPACE_RE.sub(" ", value).strip()
    return value


# Display aliases for the collection's bucket folders. Their on-disk names
# carry a leading sort marker so they sit at the top of a file listing
# ("#Compilations"); the marker is a filesystem convention, not part of the
# artist's name, so the UI prints the plain form.
#
# Keyed on the `normalize_title` fold above, which is exactly what
# `artists.normalized_name` stores — the column the library's A-Z rail
# filters and its listing sorts by (`migrations.ARTIST_ORDER_BY`). So the
# alias only ever changes what is PRINTED; where the row files is already
# decided by the fold, and the two cannot drift as long as each alias folds
# back to its own key. `_check_display_aliases` enforces exactly that.
#
# Deliberately an explicit table rather than a general leading-'#' strip:
# real artists ("#1 Dads") keep their hash.
DISPLAY_ALIASES = {"compilations": "Compilations"}


def _check_display_aliases() -> None:
    """Every alias must fold back to the key it is stored under.

    An alias that folded elsewhere would print a name whose letter disagreed
    with the row's sort position and rail bucket — the row would read
    "Zompilations" from the middle of the C run. Nothing downstream can catch
    that, so refuse it at import.
    """
    for key, shown in DISPLAY_ALIASES.items():
        if normalize_title(shown) != key:
            raise ValueError(
                f"display alias {shown!r} folds to "
                f"{normalize_title(shown)!r}, not to its key {key!r}: it "
                f"would print under one letter and sort under another"
            )


_check_display_aliases()


def display_name(name: Optional[str]) -> Optional[str]:
    """Reader-facing form of a stored artist name. Display only — the stored
    name, its match key, its sort position and every lookup keep the
    original."""
    if isinstance(name, str):
        return DISPLAY_ALIASES.get(normalize_title(name), name)
    return name


def _symbol_key(value: str) -> str:
    """Symbol-preserving key for titles that ``normalize_title`` empties out.

    ``normalize_title`` strips all punctuation, so symbol-only titles ("+",
    "÷", "( )", "✝") collapse to "" and are invisible to every tier of the
    matcher (an empty needle would substring-match anything, which is why such
    titles are otherwise refused). For those titles we still want an *exact*
    symbol match — "÷" ↔ "÷", "( )" ↔ "()". This folds case, accents and
    ligatures and removes whitespace but keeps the symbols, giving a key that
    matches by equality (never substring), so it carries no empty-needle risk.
    """
    value = value.translate(_LIGATURE_MAP)
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold()
    value = _WHITESPACE_RE.sub("", value)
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


def _fold_numbers(norm: str) -> str:
    """Replace standalone roman-numeral and number-word tokens with digits.

    Applied to already-normalized (casefolded, punct-stripped) strings.
    Symmetrically maps both sides, so the DB never needs to change. Whole
    tokens only — "Someone" and "Mixtape" are untouched."""
    return " ".join(_NUMBER_MAP.get(tok, tok) for tok in norm.split())


def _digit_multiset(value: str) -> list[str]:
    """Sorted list of maximal digit runs in ``value`` (a multiset as a sorted
    list). Used by the fuzzy tier to refuse matches whose numbers differ:
    "vol 2" and "vol 3" are textually near-identical but carry distinct digit
    runs, so they must never fuzzy-match. Applied after roman folding, so
    "step ii" ("step 2") and "step iii" ("step 3") are caught too.

    Leading zeros are stripped first: zero-padding is a formatting choice, not
    a different number, so "Sampler 05" and "Sampler 5" must compare equal
    while "Volume 03" and "Volume 01" still differ."""
    return sorted(run.lstrip("0") or "0"
                  for run in _DIGIT_RUN_RE.findall(value))


def _noise_token_equivalent(a_tokens: list[str], b_tokens: list[str]) -> bool:
    """True if ``a_tokens`` and ``b_tokens`` are the same title modulo
    noise tokens that one side *added or omitted* (e.g. "sunshine part 3"
    vs "sunshine 3").

    A noise token may match against *absence* on the other side, but never
    against a *different* token. This is the "shorter is the longer with
    only-noise tokens deleted" (order-preserving subsequence) relation, which
    correctly rejects substitutions like "Live EP" vs "Live LP" and
    "Songs Vol" vs "Songs Side" — both sides carry a token in the same slot
    and the tokens differ, so neither is a noise-only deletion of the other.

    Order is preserved (unlike a set comparison), so "Love Hate" and
    "Hate Love" do not match here.

    The caller passes tokens already run through ``_fold_units``, so "vol" and
    "volume" arrive as one token and are not seen as a substitution at all.
    That distinction is the point: two spellings of one word may swap, two
    different words may not.
    """
    if len(a_tokens) < len(b_tokens):
        shorter, longer = a_tokens, b_tokens
    else:
        shorter, longer = b_tokens, a_tokens
    # Require at least one token to differ in count via a dropped noise token;
    # an exact sequence match is already handled by the caller.
    if len(shorter) == len(longer):
        return False
    # An empty needle is satisfied by any all-noise title, which is the
    # empty-needle hazard _symbol_key exists to avoid. find_matching_album
    # never passes one, but this must not depend on the caller.
    if not shorter:
        return False
    # And the same guard _contains_token_run applies one tier earlier: a needle
    # that is a single throwaway word would otherwise still wildcard, so
    # Jethro Tull's "A" would match a "Side A" here having been refused there.
    # If the album really is titled "A", the exact tier has already claimed it.
    if len(shorter) == 1 and shorter[0] in _UNSPECIFIC_TOKENS:
        return False
    i = 0
    for tok in longer:
        if i < len(shorter) and shorter[i] == tok:
            i += 1
        elif tok in _NOISE_TOKENS:
            # Extra token on the longer side, and it's noise — skip it.
            continue
        else:
            # Extra non-noise token, or a mismatch that isn't a noise drop.
            return False
    return i == len(shorter)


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


def _token_forms(raw: str, norm: str) -> tuple[str, ...]:
    """Normalized forms of a title to compare on token boundaries.

    ``normalize_title`` strips "_" with no replacement so that "4_00 AM" and
    "4:00 AM" agree. On a split release the same "_" stands in for a "/" and
    welds two words into one — "Plumpy Chunks_Electric Disco" becomes
    "plumpy chunkselectric disco" — which hides the token boundary the substring
    tier needs. So an underscored title is also offered with "_" as a separator.
    Both forms are tried and either may match; the underscore is genuinely
    ambiguous, exactly as ``artist_path_fold_key`` treats it for artist names.
    """
    if "_" not in raw:
        return (norm,)
    alt = normalize_title(raw.replace("_", " "))
    return (norm,) if alt == norm else (norm, alt)


def _contains_token_run(a_norm: str, b_norm: str) -> bool:
    """True when one normalized title contains the other as a whole run of tokens.

    The substring tier used a bare ``in``, which made any one- or two-character
    album title a substring of nearly every folder name — a wildcard inside its
    own artist's catalogue. Measured on a real library: "Now" matched "All We
    Know Is Falling" (inside "know"), "Go" matched "God Forgives, I Don't",
    "A" matched "Minstrel in the Gallery", and 55 such albums had already been
    marked owned. That is doubly wrong: the real album stays unowned, and an
    album the collection does not have looks owned, so it is never fetched.

    The guard is token alignment rather than a minimum length, because short
    titles are perfectly valid when they stand on their own — "C.M.B." really is
    the album behind "C.M.B. (Expanded Edition)". Keep this in sync with the
    hand-copied matcher in the ``seekr`` CLI.
    """
    a, b = a_norm.split(), b_norm.split()
    if len(a) > len(b):
        a, b = b, a
    if not a:
        return False
    # A title that normalizes to a single throwaway word would still match
    # anything containing that word ("A Song For Jeffrey" -> "A",
    # "Armand Van Helden EP" -> "EP"). If the album really is titled "EP", its
    # folder is "EP (year)" and the exact tier has already claimed it, so this
    # only ever discards a wrong answer.
    if len(a) == 1 and a[0] in _UNSPECIFIC_TOKENS:
        return False
    return any(b[i:i + len(a)] == a for i in range(len(b) - len(a) + 1))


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
      3. Substring match on TOKEN BOUNDARIES (shortest title wins — most
         specific). Aligned to whole tokens so a one-character title is not a
         substring of every folder name; see _contains_token_run.
      4. Roman-numeral folding + noise-token tolerance ("Step I" ↔ "Step 1",
         "Sunshine Part 3" ↔ "Sunshine 3", "Vol. 2" ↔ "Volume 2")
      5. Space-fold exact match ("FunZone" ↔ "Fun Zone")
      6. Fuzzy: high character-similarity for typos/spelling drift
         ("Farewell Andromedia" ↔ "Farewell Andromeda"). Guarded by a digit
         multiset check (so "Vol 1" never matches "Vol 2") and a minimum
         length, and only consulted when no earlier tier matched.

    Ties within each tier are broken by earliest year, then by title length;
    the fuzzy tier additionally prefers the highest similarity ratio.

    A title that normalizes to nothing because it is *all symbols* (e.g. "+",
    "÷", "( )", "✝") can't go through the tiers above (an empty needle would
    substring-match anything). It instead gets an exact symbol-key match
    (``_symbol_key``), so Ed Sheeran's "÷" matches "÷" but never an arbitrary
    candidate. A title that is empty even by that key returns None, and
    candidates whose title normalizes to nothing are skipped by the main tiers.
    """
    local_norm = normalize_title(local_title)
    candidates = list(candidates)  # materialise for multi-pass

    if not local_norm:
        # Symbol-only title: fall back to an exact symbol-key match. Equality,
        # not containment, so there's no empty-needle hazard.
        local_sym = _symbol_key(local_title)
        if not local_sym:
            return None
        sym_matches = [
            c for c in candidates
            if (t := c.get(title_key)) and _symbol_key(t) == local_sym
        ]
        if sym_matches:
            return min(
                sym_matches,
                key=lambda c: (c.get(year_key) or 9999, len(c.get(title_key, ""))),
            )
        return None

    # Computed once: the substring tier compares every candidate against these.
    local_forms = _token_forms(local_title, local_norm)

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
        elif any(_contains_token_run(a, b)
                 for a in local_forms
                 for b in _token_forms(title, remote_norm)):
            substring.append(candidate)

    if exact_year:
        return min(exact_year, key=lambda c: (c.get(year_key) or 9999))

    if exact_title:
        return min(exact_title, key=lambda c: (c.get(year_key) or 9999))

    if substring:
        return min(substring, key=lambda c: len(c.get(title_key, "")))

    # Tier 4: roman numeral folding + noise-token tolerance.
    # "Step I" ↔ "Step 1" (roman), "Sunshine Part 3" ↔ "Sunshine 3" (noise
    # token "part" dropped on one side) and "Vol. 2" ↔ "Volume 2" (the same
    # unit word abbreviated, see _UNIT_ABBREV) all land here.
    folded_local = _fold_numbers(local_norm)
    local_tokens = folded_local.split()
    local_units = _fold_units(local_tokens)
    tier4: list[T] = []
    for candidate in candidates:
        title = candidate.get(title_key)
        if not title:
            continue
        folded_remote = _fold_numbers(normalize_title(title))
        if not folded_remote:
            continue
        if folded_local == folded_remote:
            tier4.append(candidate)
            continue
        remote_units = _fold_units(folded_remote.split())
        if (local_units == remote_units
                or _noise_token_equivalent(local_units, remote_units)):
            tier4.append(candidate)

    if tier4:
        return min(
            tier4,
            key=lambda c: (c.get(year_key) or 9999, len(c.get(title_key, ""))),
        )

    # Tier 5: space-fold match — titles identical modulo whitespace placement
    # (e.g. "FunZone" vs "Fun Zone") collapse to the same string here.
    local_nospace = local_norm.replace(" ", "")
    tier5: list[T] = []
    for candidate in candidates:
        title = candidate.get(title_key)
        if not title:
            continue
        if normalize_title(title).replace(" ", "") == local_nospace:
            tier5.append(candidate)

    if tier5:
        return min(
            tier5,
            key=lambda c: (c.get(year_key) or 9999, len(c.get(title_key, ""))),
        )

    # Tier 6: fuzzy. Typos and spelling drift ("Farewell Andromedia" vs
    # "Farewell Andromeda") survive every exact tier above. Accept a candidate
    # only when its roman-folded title is highly similar to the local one AND
    # carries the same digit runs — the digit guard is what stops numbered
    # siblings ("Vol 1"/"Vol 2", "Step II"/"Step III") from collapsing. Short
    # titles are excluded: there one edit swings the ratio too far to trust.
    local_digits = _digit_multiset(folded_local)
    best_ratio = 0.0
    best: Optional[T] = None
    for candidate in candidates:
        title = candidate.get(title_key)
        if not title:
            continue
        folded_remote = _fold_numbers(normalize_title(title))
        if len(folded_remote) < MIN_FUZZY_LEN or len(folded_local) < MIN_FUZZY_LEN:
            continue
        if _digit_multiset(folded_remote) != local_digits:
            continue
        ratio = SequenceMatcher(None, folded_local, folded_remote).ratio()
        if ratio < FUZZY_RATIO:
            continue
        # Prefer the closest match; break ties by earliest year then shortest
        # title, mirroring the deterministic ordering of the tiers above.
        key = (ratio, -(candidate.get(year_key) or 9999),
               -len(candidate.get(title_key, "")))
        if best is None or key > (
            best_ratio, -(best.get(year_key) or 9999),
            -len(best.get(title_key, "")),
        ):
            best_ratio, best = ratio, candidate

    if best is not None:
        return best

    return None
