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
from typing import Iterable, Optional, TypeVar, NamedTuple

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


def album_key(title: str) -> str:
    """The album's stored identity: ``albums.normalized_title``.

    ``normalize_title``, except a title it empties out keeps its symbols via
    ``_symbol_key``. The albums table is UNIQUE on (artist_id,
    normalized_title), so with the bare fold every symbol-only title of an
    artist shared the key "" and was upserted into ONE row — Ed Sheeran's
    "+", "×", "÷", "=" and "-" became a single album. Anything that computes
    a key to compare against the stored column must use this, not
    ``normalize_title``. Titles with any letter or digit are unchanged.
    """
    return normalize_title(title) or _symbol_key(title)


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

    Strategy (deterministic). The tiers keep their historical numbers, but are
    tried in the order 1, 2, 4, 5, 3, 6: tiers 4 and 5 are equivalences
    modulo spelling, stronger evidence than tier 3's containment, and ran
    after it once let "Step II" bind to "Step" beside a real "Step 2".
      1. Exact normalized-title match with year within tolerance
      2. Exact normalized-title match (year ignored)
      3. Substring match on TOKEN BOUNDARIES (shortest title wins — most
         specific). Aligned to whole tokens so a one-character title is not a
         substring of every folder name; see _contains_token_run. Refused for
         a numbered sibling ("Greatest Hits" vs "Greatest Hits Vol. 2"); see
         _numbered_sibling.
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
    local_folded_forms = [_fold_numbers(a) for a in local_forms]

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
                 and not _numbered_sibling(fa, _fold_numbers(b))
                 for a, fa in zip(local_forms, local_folded_forms)
                 for b in _token_forms(title, remote_norm)):
            substring.append(candidate)

    if exact_year:
        return min(exact_year, key=lambda c: (c.get(year_key) or 9999))

    if exact_title:
        return min(exact_title, key=lambda c: (c.get(year_key) or 9999))

    # Tiers 4 and 5 are equivalences modulo spelling, so they run BEFORE the
    # substring tier, which is mere containment. In the opposite order,
    # containment won whenever the catalogue also held the shorter title:
    # "Greatest Hits Vol. 2" bound to "Greatest Hits" beside a real
    # "Greatest Hits Volume 2", and "Step II" to "Step" beside "Step 2".
    equivalent = _equivalent_tiers(local_norm, candidates, title_key, year_key)
    if equivalent is not None:
        return equivalent

    if substring:
        return min(substring, key=lambda c: len(c.get(title_key, "")))

    folded_local = _fold_numbers(local_norm)
    return _fuzzy_tier(folded_local, candidates, title_key, year_key)


# Noise words that number a PART of one release (a disc or vinyl side of it)
# rather than a release in a series. _numbered_sibling never treats them as a
# sequel number's unit.
_PART_OF_RELEASE_TOKENS = frozenset({"disc", "disk", "side"})


def _numbered_sibling(a_folded: str, b_folded: str) -> bool:
    """True when the longer title is the shorter one plus ONLY a sequel number
    (and optional unit/noise words): "greatest hits vol 2" vs "greatest hits",
    "step 2" vs "step". Those are different releases in a series, so the
    substring tier must not bind one to the other -- it did, marking volume 1
    owned from a volume 2 folder, and leaving the real album unowned.

    Numbers are short digit runs after roman folding. A four-digit run is a
    year or an edition ("Dummy 1994"), not a sequel, so it does not count. The
    number must TRAIL the shared title, as a sequel number does: a leading one
    is a prefix, not a sequel -- "808_90" really is 808 State's "90".
    """
    a, b = a_folded.split(), b_folded.split()
    if len(a) > len(b):
        a, b = b, a
    if not a or b[:len(a)] != a:
        return False
    extra = b[len(a):]
    # "Album Disc 2" / "Album Side 1" is one part of the SAME release, not a
    # sequel: containment is the right answer there, so it is not a sibling.
    if any(t in _PART_OF_RELEASE_TOKENS for t in extra):
        return False
    numbers = [t for t in extra if t.isdigit() and len(t) <= 3]
    return bool(numbers) and all(t in _NOISE_TOKENS or t in numbers
                                 for t in extra)


def _equivalent_tiers(local_norm: str, candidates: list, title_key: str,
                      year_key: str):
    """Tiers 4 and 5 of find_matching_album, or None when neither matches."""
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
    return None


def _fuzzy_tier(folded_local: str, candidates: list, title_key: str,
                year_key: str):
    """Tier 6 of find_matching_album, or None."""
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


# ---------------------------------------------------------------------------
# Folder <-> credit name matching
#
# Deciding whether a directory named `Motorhead` is the artist an API calls
# `Motörhead`, or whether `Captain Hook, Freedom Fighters` is the credit a
# search answered with. This is a COLLISION GUARD, not a name nicety: it is
# what stops a numeric tag id or a name-search hit binding a folder to the
# wrong artist row, written silently.
#
# It lived in the `seekr` CLI, with a hand-copied mirror in
# diagnostics/diagnose_resolution.py whose own comment said so. Three copies of
# a guard is worse than one, so it lives here now -- the module both images
# already carry and the diagnostics already import.
# ---------------------------------------------------------------------------




# Punctuation that two spellings of ONE artist disagree about. Folded only
# after the plain compare has failed, so an exact match never pays for it.
#
# Dashes are NORMALISED (every Unicode dash becomes "-"): a folder carrying
# U+2010 and a source carrying U+002D are the same name typed by different
# tools. Apostrophes are DROPPED rather than normalised, because the two
# spellings differ by the character's presence, not its codepoint --
# "Stereo MC's" and "Stereo MCs" are one artist, and "The B-52's" reaches
# the filesystem without its apostrophe as often as with it.
#
# Nothing here can merge two artists who differ by a LETTER; the compare is
# still an equality, just on a spelling-normalised form.
_PUNCT_VARIANTS = {
    0x2010: "-", 0x2011: "-", 0x2012: "-", 0x2013: "-", 0x2014: "-",
    0x2015: "-", 0x2212: "-",
    0x0027: None, 0x2018: None, 0x2019: None, 0x02BC: None, 0x00B4: None,
    0x0060: None,
}


# Characters a tagger must replace to put an artist name on a filesystem. beets'
# stock `replace:` rules cover path separators, the Windows-reserved set, and a
# leading or trailing dot; every one of them becomes "_". The replacement is
# lossy and not invertible — "_" could have been any of these, or a real
# underscore — so matching folds them all, plus "_" itself, onto one placeholder
# rather than trying to guess which character was lost.
#
# Interior dots are folded too. beets only replaces a *trailing* one, but that is
# enough: "R.E.M." on disk is "R.E.M_", and only folding every dot makes the two
# compare equal without special-casing position.
_PATH_SANITISED_CHARS = '\\/<>:"?*|._'


_PATH_FOLD_TABLE = {ord(ch): "_" for ch in _PATH_SANITISED_CHARS}


# beets' default `replace` map (config_default.yaml), in its own order --
# what it applies to every path component before writing a directory. It is
# why the folder on disk is not the artist's name: `R.E.M.` reaches the
# filesystem as `R.E.M_`, `Nu:Logic` as `Nu_Logic`, `Roni Size / Reprazent`
# as `Roni Size _ Reprazent`.
#
# Copied rather than imported: the CLI ships standalone on the collection
# host and cannot import beets. If a site overrides `replace`, this stops
# matching that site's folders -- it can only ever fail to match, never
# match the wrong artist, because the compare is still an equality.
#
# The ORDER is beets' own and is load-bearing: `^-` runs LAST, after the
# whitespace strips, so " -Foo" reaches the filesystem as "_Foo" and not
# "-Foo". A tuple holding the same rules in a different order is a silent
# divergence from the only thing this table is for.
_BEETS_PATH_REPLACE = (
    (re.compile(r"[\\/]"), "_"),
    (re.compile(r"^\."), "_"),
    (re.compile(r"[\x00-\x1f]"), "_"),
    (re.compile(r"[<>:\"\?\*\|]"), "_"),
    (re.compile(r"\.$"), "_"),
    (re.compile(r"\s+$"), ""),
    (re.compile(r"^\s+"), ""),
    (re.compile(r"^-"), "_"),
)


# A library-catalogue folder name moves a leading article to the end:
# "Beach Boys, The". English and small ON PURPOSE -- all 9 of the measured
# folders use "The", and the only other trailing-comma names in that
# population are real collaborations ("Sunchase, X.S.I."), so a wider set
# (Los, Die, Le) would be guessing at data nobody has looked at. A/An cost
# nothing and are the same convention.
_INVERTED_ARTICLE_RE = re.compile(
    r"^(?P<stem>.+?)\s*,\s*(?P<article>the|an|a)\s*$", re.IGNORECASE)


_COLLAB_SEP_RE = re.compile(
    r"\s*[,;&×•]\s*"
    r"|\s+w?[+/_]\s+"
    # The tail absorbs the punctuation taggers hang off these words:
    # "vs.", "V's", "Presents...".
    r"|\s+(?:feat|ft|featuring|vs|versus|v|and|with|meets?|presents?|pres|x)"
    r"\b\.{0,3}'?s?\s+",
    re.IGNORECASE,
)


# Separators that join multiple artists in a collection directory name,
# e.g. "$uicideboy$, Germ", "Jay-Z & Kanye West", "Future feat. Drake".
# Two classes: punctuation (optional surrounding whitespace) and word
# markers (which MUST be whitespace-delimited so they can't match inside a
# name like "Defeated"). Deliberately conservative: '/' is excluded (it
# appears in names like "AC/DC"), as are "and"/"with"/"x" (too common
# inside real artist names).
# How a directory name splits into the artists it credits. Taggers are wildly
# inconsistent here, and every separator missing from this set costs a whole
# folder: the numeric tag naming one contributor is rejected by
# _name_matches_credit, the scan falls through to a Discogs name search for the
# full credit string, and that finds nothing.
#
# Two classes, deliberately treated differently:
#   - punctuation that joins credits even written tight ("$uicideboy$, Germ");
#   - symbols that join credits ONLY when spaced. The whitespace is the entire
#     signal: beets rewrites a "/" credit to "_" on disk, so "Ben Sims _ Mark
#     Broom" is two artists while "AC_DC" — its "AC/DC" — is one, and
#     "Dev_Null" is one either way.
#
# They are applied in THREE passes, tightest first, because a separator can
# occur INSIDE one artist's name rather than between two. Whatever a cautious
# split recovers, a more aggressive one can never take:
#
#   1. _CREDIT_LIST_SEP_RE — only what separates items in a *list* (", ;").
#      "&" is deliberately absent: it is inside an artist's own name far more
#      often than it joins two ("Chase & Status", "Dom & Roland",
#      "Camo & Krooked"), so splitting on it at the same time as "," destroys
#      the primary credit and a correct id gets rejected as a name mismatch.
#   2. _CREDIT_PUNCT_SEP_RE — adds "&" and friends. "1 X 1 X" is a real artist
#      and this pass isolates it exactly where the word pass would shred it.
#   3. _COLLAB_SEP_RE — adds the separator words.
#
# When a new case appears, add a tighter rung; do NOT widen an existing one.
# Widening is what produced both regressions this ladder exists to prevent.
_CREDIT_LIST_SEP_RE = re.compile(r"\s*[,;]\s*")


_CREDIT_PUNCT_SEP_RE = re.compile(r"\s*[,;&×•]\s*")


def artist_lookup_key(name: str) -> str:
    """Normalize an artist name for use as a dict key.

    Unicode NFC + casefold handles the macOS-vs-Linux filename normalization
    drift (macOS prefers NFD on disk, Discogs returns NFC, and casefold
    alone treats them as different strings).
    """
    return unicodedata.normalize("NFC", name).casefold().strip()


def artist_path_fold_key(name: str) -> str:
    """Lookup key tolerant of the character loss a filesystem forces on a name.

    'R.E.M.' can't be a directory, so a tagger writes 'R.E.M_' — and no amount of
    normalising makes those equal, which is why an artist like that is never
    matched by name and its albums never get marked owned.

    Strictly a FALLBACK for artist_lookup_key: folding is lossy, so it can map
    two genuinely different artists ('AC/DC' and 'AC.DC') onto one key. Callers
    must use it only when the exact key missed, and must refuse to guess when it
    is ambiguous — see _lookup_artist_by_dir_name.
    """
    return artist_lookup_key(name).translate(_PATH_FOLD_TABLE)


def _beets_pathsafe(name: str) -> str:
    """The directory name beets would write for `name`."""
    out = name or ""
    for pattern, repl in _BEETS_PATH_REPLACE:
        out = pattern.sub(repl, out)
    return out


def _uninvert_article(name: str) -> Optional[str]:
    """"Beach Boys, The" -> "The Beach Boys". None when not inverted.

    A stem is REQUIRED, so ", The" is not an inversion, and the tail must be
    an article, so "Sunchase, X.S.I." and "Earth, Wind & Fire" are left alone
    for the credit splitter to handle.
    """
    match = _INVERTED_ARTICLE_RE.match(name or "")
    if not match:
        return None
    return f"{match.group('article')} {match.group('stem')}"


def _name_matches(api_name: str, dir_name: str) -> bool:
    """Exact compare, then the same compare on a spelling-normalised form.

    NOT byte-exact any more, and this primitive is SHARED: it also compares
    album titles in the numeric album-id tie-break, so the punctuation fold
    reaches that path too. Intended there -- it turns "neither title
    matches, decline" into "one matches, pick it" far more often than into
    "both match, coin flip" -- but it is a real behaviour change to that
    path, so it is pinned by its own tests rather than left implied.
    """
    if not api_name or not dir_name:
        return False
    nfc = lambda s: unicodedata.normalize("NFC", s).casefold().strip()
    api_key, dir_key = nfc(api_name), nfc(dir_name)
    if api_key == dir_key:
        return True
    folded_api = api_key.translate(_PUNCT_VARIANTS)
    folded_dir = dir_key.translate(_PUNCT_VARIANTS)
    # A name made only of folded punctuation folds to nothing, and two
    # nothings must not compare equal.
    return bool(folded_api) and folded_api == folded_dir


def _name_matches_bare(api_name: str, dir_name: str) -> bool:
    """`_name_matches`, ignoring Discogs' `(N)` disambiguation suffix.

    Discogs distinguishes same-named artists with a trailing integer -- the
    person is `Alice Cooper (2)` -- and a collection folder carries no such
    suffix. The Discogs artist search
    (`sourcelookup.search_discogs_artist`) has stripped it on BOTH sides since
    it was written, and says in its docstring that doing so is what makes a
    disambiguated artist findable at all. **The TAG path did not**, so an
    explicit, correct Discogs artist id was rejected as
    `tag_resolve_name_mismatch` and the folder fell through to the very name
    search that then refused it as ambiguous -- refusing *because* there are
    two Alice Coopers, which is the question the discarded tag had already
    answered. Measured over the albums that resolved to nothing: **66 of 74
    distinct (folder, tag) pairs, 83 albums.**

    Stripped on both sides, mirroring that search. Only a trailing
    parenthesised integer goes, so `Godspeed You! Black Emperor` keeps its
    punctuation and `Sunn O)))` keeps its brackets.

    **The API name is also tried in the form beets would have WRITTEN it**
    (`_beets_pathsafe`), because the folder is the sanitised string and this
    compare is exact: `R.E.M.` never equalled the `R.E.M_` on disk, so a
    correct numeric tag id was rejected as `tag_resolve_name_mismatch` and
    the folder fell through to a Discogs name search that then found the
    same artist by guessing.

    **Sizing, and what is actually measured.** 53 albums over 23 folders in
    the 2026-08-09 dry run carry the `_` marker in `tag_ids_unresolvable`
    (68) -- that is the population, not the yield. Replaying that run's
    fallback report confirms **15 albums over 8 folders**, the subset where
    the report recorded a source name to compare (`Special D_`==`Special D.`,
    `Åre_gone`==`Åre:gone`, `Roni Size _ Reprazent`==`Roni Size / Reprazent`).
    The rest depends on the name behind each discarded tag id, which only a
    live re-run can answer. 0 pairs regressed.

    Sanitising runs API -> folder ONLY. Treating `_` as a wildcard on the
    folder side would let `AC` satisfy `AC_DC` and `Dev Null` satisfy
    `Dev_Null` -- strings beets could not have produced.
    """
    if _name_matches(api_name, dir_name):
        return True
    if _name_matches(_beets_pathsafe(api_name), dir_name):
        return True
    bare_api = strip_disambiguation(api_name or "")
    bare_dir = strip_disambiguation(dir_name or "")
    if bare_api == (api_name or "") and bare_dir == (dir_name or ""):
        return False          # nothing to strip; the compares above said no
    return (_name_matches(bare_api, bare_dir)
            or _name_matches(_beets_pathsafe(bare_api), bare_dir))


def _name_matches_credit(api_name: str, dir_name: str) -> bool:
    """Like _name_matches, but tolerant of multi-artist (collaboration)
    directory names.

    A numeric (Deezer/Discogs) artist-id tag identifies ONE contributor,
    but the directory for a collaboration is named for the whole credit —
    e.g. "$uicideboy$, Germ". Disambiguating that id by exact-matching the
    resolved artist name against the full directory name then fails, and a
    correct, explicit id gets rejected (tag_resolve_name_mismatch). So when
    the directory name parses into multiple credited artists, also match
    against any single component.

    Three passes, tightest first, and the first to match wins. A separator can
    sit *inside* a credit rather than between two: "&" inside "Chase & Status",
    the word "x" inside "1 X 1 X". Each looser pass shreds what the tighter one
    isolates, so trying list punctuation before "&" before the separator words
    is what keeps a multi-word primary credit intact.

    Every comparison goes through `_name_matches_bare`, so Discogs'
    disambiguation suffix is ignored at each pass rather than only the first
    -- a disambiguated artist inside a collaboration folder has to bind too.

    **The inverted-article form is tried BEFORE any splitting**, because the
    comma that makes "Beach Boys, The" look like a credit is the same comma
    the tightest pass splits on -- and once split, neither "Beach Boys" nor
    "The" matches "The Beach Boys", so the folder fell through to a name
    search. That rejected a correct, explicit numeric id and then let a
    Discogs name search find the same artist by guessing: 9 of the 70 artists
    in B0's priority bucket, and the largest single pattern behind
    `tag_resolve_name_mismatch`.
    """
    if _name_matches_bare(api_name, dir_name):
        return True
    uninverted = _uninvert_article(dir_name)
    if uninverted is not None and _name_matches_bare(api_name, uninverted):
        return True
    for sep in (_CREDIT_LIST_SEP_RE, _CREDIT_PUNCT_SEP_RE, _COLLAB_SEP_RE):
        parts = [p for p in sep.split(dir_name) if p.strip()]
        if len(parts) > 1 and any(_name_matches_bare(api_name, p)
                                  for p in parts):
            return True
    # Last, and only after every whole-name compare above has failed: the
    # SOURCE's own name may itself be a multi-credit string. Deezer mints a
    # collaboration pseudo-artist routinely -- id 1467795 is literally named
    # "Captain Hook, Freedom Fighters" -- and no single directory component
    # can ever equal it, so the passes above reject a correct, explicit tag
    # id and the folder falls through to a name search that guesses.
    #
    # Only the LIST rung splits the API side. "&" lives inside an artist's
    # own name far more often than it joins two, so splitting there would let
    # "Chase & Status" be satisfied by a folder crediting "Chase" -- the
    # regression the dir-side ladder already exists to prevent.
    #
    # EVERY credit the source names must be present in the folder. "both
    # sides split" is NOT the guard it reads as: "Earth, Wind & Fire"
    # contains a comma, so it splits too, and an any() over the cross
    # product then made ONE shared fragment enough -- "Earth, Wind & Fire"
    # was satisfied by the folder "Earth, Roots & Water", and "Tyler, The
    # Creator" by any folder crediting a Tyler. Since this same function is
    # the gate on the name-search guess, that re-opened the exact hole the
    # gate was added to close.
    #
    # Subset admits the measured case and nothing looser: Deezer's
    # pseudo-artist "Captain Hook, Freedom Fighters" has both of its credits
    # present in the folder, while a single artist whose own name carries a
    # comma names credits the folder does not.
    api_parts = [p for p in _CREDIT_LIST_SEP_RE.split(api_name) if p.strip()]
    dir_parts = [p for p in _CREDIT_LIST_SEP_RE.split(dir_name) if p.strip()]
    if len(api_parts) > 1 and len(dir_parts) > 1:
        return all(any(_name_matches_bare(a, d) for d in dir_parts)
                   for a in api_parts)
    return False


def _search_exactness_holds(api_name: str, dir_name: str) -> bool:
    """The Discogs artist search's OWN exactness test, re-applied by name.

    `sourcelookup.search_discogs_artist` returns two very different things
    through one return type: a hit it certified `exact` against the query,
    and — when nothing was exact — `results[0]`, a bare guess. The caller
    cannot tell them apart, so the refusal gate in
    `collectionscan.resolve_from_name` re-runs the test rather than
    second-guessing it with a stricter comparison and throwing away hits this
    layer had already validated.

    Deliberately NOT used by `_name_matches_credit`: `normalize_title` drops
    punctuation and underscores wholesale, which is right for "did this
    answer my query" and wrong for the cross-namespace numeric-id collision
    guard, where the folder name is the only thing separating two artists.
    """
    if not api_name or not dir_name:
        return False
    return (normalize_title(strip_disambiguation(api_name))
            == normalize_title(strip_disambiguation(dir_name)))


# ---------------------------------------------------------------------------
# Why an album matched nothing
#
# Attributing a failed match to its cause, for the scan's --diagnose. Run only
# AFTER find_matching_album has returned None for the same inputs, so every
# tier is known to have failed; it re-walks the candidates by raw character
# similarity, deliberately ignoring the matcher's own guards, so it can report
# not just "no match" but WHICH guard or gap was responsible.
#
# Moved here from the CLI, which was its only home. It has no counterpart to
# drift against -- it is a reader of this module's thresholds, so it belongs
# beside them rather than in a file that is being deleted.
# ---------------------------------------------------------------------------

class NoMatchDiagnosis(NamedTuple):
    """Why find_matching_album returned None, for the scan's --diagnose mode.

    `reason` is a stable category slug (also used as the suffix of a summary
    stat key); `detail` is a human-readable sentence; `closest`/`ratio` name
    the nearest candidate by raw character similarity (`closest` is None when
    the artist had no usable candidates). The slugs partition every no-match
    into one actionable bucket so recurring root causes are countable."""
    reason: str
    detail: str
    closest: Optional[str]
    ratio: float


# Similarity floor for calling a rejected candidate a "near miss" rather than
# an unrelated title. A closest candidate landing in [NEAR_MISS_RATIO,
# FUZZY_RATIO) is similar enough that it's probably the same release with title
# drift the matcher couldn't bridge — worth a human look (threshold tuning, a
# stray edition suffix, etc.).
NEAR_MISS_RATIO = 0.60


def _classify_no_match(
    local_title: str,
    local_year: Optional[int],
    candidates: list[T],
    title_key: str = "title",
    year_key: str = "year",
    fetch_failed: bool = False,
) -> NoMatchDiagnosis:
    """Attribute a single no-match to its most actionable cause.

    Run only *after* find_matching_album has already returned None for the
    same inputs, so every matcher tier is known to have failed. This re-walks
    the candidates to find the nearest title by raw character similarity —
    deliberately ignoring the matcher's digit/length guards — so it can report
    not just "no match" but *which* guard or gap was responsible.

    ``fetch_failed`` says the candidate list is empty because a
    GET /artists/{id}/albums failed, not because the row holds no albums. The
    two are indistinguishable from the list alone, and conflating them blames
    the data for what is really a transport failure.
    """
    local_norm = normalize_title(local_title)
    if not local_norm:
        return NoMatchDiagnosis(
            "unmatchable-title",
            f"title {local_title!r} normalizes to nothing "
            "(pure punctuation/symbols); rename the folder to real text",
            None, 0.0,
        )

    if not candidates:
        if fetch_failed:
            return NoMatchDiagnosis(
                "discography-fetch-failed",
                "the album list could not be fetched from the Seekr API "
                "(see the failed albums for artist_id= lines above) — this is "
                "a transport failure, NOT a data problem; the folder stays "
                "out of the incremental cache and is retried next scan",
                None, 0.0,
            )
        return NoMatchDiagnosis(
            "empty-discography",
            "the resolved artist row has no albums — usually a shell row a "
            "name search created for a joint credit that the source has no "
            "releases under; the real release sits under the individual "
            "artists",
            None, 0.0,
        )

    folded_local = _fold_numbers(local_norm)
    local_digits = _digit_multiset(folded_local)

    # Nearest candidate by raw similarity, with no guards applied, so we can
    # explain *why* a near-identical title was still rejected.
    best: Optional[T] = None
    best_ratio = -1.0
    best_digits_match = False
    best_remote_len = 0
    for candidate in candidates:
        title = candidate.get(title_key)
        if not title:
            continue
        folded_remote = _fold_numbers(normalize_title(title))
        if not folded_remote:
            continue
        ratio = SequenceMatcher(None, folded_local, folded_remote).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best = candidate
            best_digits_match = _digit_multiset(folded_remote) == local_digits
            best_remote_len = len(folded_remote)

    if best is None:
        return NoMatchDiagnosis(
            "empty-discography",
            "every candidate album has an empty/unnormalizable title",
            None, 0.0,
        )

    closest = best.get(title_key)
    # A candidate at/above FUZZY_RATIO that still didn't match can only have
    # been blocked by the fuzzy tier's two guards: the minimum-length check or
    # the digit-multiset check (an exact/substring hit would have matched in an
    # earlier tier and we'd never be here). The matcher applies the length
    # guard first and it gates the tier entirely, so attribute to length before
    # digits when both would fire — fixing the digits wouldn't help while a
    # title is still too short.
    local_too_short = len(folded_local) < MIN_FUZZY_LEN
    remote_too_short = best_remote_len < MIN_FUZZY_LEN
    if best_ratio >= FUZZY_RATIO and (local_too_short or remote_too_short):
        if local_too_short and remote_too_short:
            which = "both titles are"
        elif local_too_short:
            which = "the local title is"
        else:
            which = "the closest candidate is"
        return NoMatchDiagnosis(
            "too-short-for-fuzzy",
            f"closest title is highly similar but {which} under "
            f"{MIN_FUZZY_LEN} normalized chars, so the fuzzy tier was skipped",
            closest, best_ratio,
        )
    if best_ratio >= FUZZY_RATIO and not best_digits_match:
        return NoMatchDiagnosis(
            "digit-mismatch",
            "closest title is near-identical but its numbers differ "
            "(numbered/dated sibling); rejected on purpose to avoid "
            "collapsing 'Vol 1' into 'Vol 2'",
            closest, best_ratio,
        )
    if best_ratio >= NEAR_MISS_RATIO:
        return NoMatchDiagnosis(
            "near-miss",
            f"closest title is similar but below the {FUZZY_RATIO:.2f} fuzzy "
            "threshold; likely the same release with title drift the matcher "
            "couldn't bridge",
            closest, best_ratio,
        )
    return NoMatchDiagnosis(
        "not-in-discography",
        "no similar title in the artist's discography — the album is likely "
        "missing upstream, or the folder resolved to the wrong artist",
        closest, best_ratio,
    )
