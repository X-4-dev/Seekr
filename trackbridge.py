"""trackbridge.py - turn a named track into a global identifier.

    title + artist + duration -> Deezer /search/track (accept within +/-Ns)
                              -> /track/{id} -> ISRC
                              -> MB artist (96.7%) / Deezer artist (100%)

This is what keeps the import residue off an operator queue. A review list is
not a plan: the Mixed-Discography and Duplicate-Artist pages already proved
that by offering two integers and no catalogue context, and escalating ~10%
of every import to one is a worse outcome than the defect it reports.

Pure rules only -- the IO lives in sync.py, matching how artistresolve is
split. Every decision here is a threshold on something countable: seconds of
duration difference, or an exact string. No scores, no probabilities.
"""

from __future__ import annotations

import re
from typing import Optional

#: Seconds of duration difference still treated as the same recording.
#:
#: DERIVED, not guessed -- P0.3's second half, 2026-08-07
#: (`tools/probe_p03_bridge_tolerance.py`), swept 1/2/3/5/10s over the same
#: 120 ground-truth tracks C29/C30 were measured on:
#:
#:      tol      reach     ARTIST precision
#:       1s      79.2%          100%
#:       2s      84.2%          100%
#:       3s      89.2%          100%     <- the old provisional value
#:       5s      90.8%          100%     <- here
#:      10s      90.8%          100%
#:
#: The decision rule was fixed in advance: keep the tightest tolerance whose
#: precision is >= the +/-3s measurement, preferring reach only where
#: precision does not fall. Precision does not fall anywhere in the swept
#: range, so the second clause decides it -- and reach SATURATES at 5s. 10s
#: buys nothing further and recovers two fewer exact ISRCs.
#:
#: **Read the flat precision column as a limit of the corpus, not as licence
#: to widen further.** The ground truth searches `artist:"X" track:"Y"`, so
#: the correct artist is the credited one by construction and nearly every
#: hit is already right -- this corpus cannot punish a loose tolerance. It is
#: the same shape as section 5.7.2's level-2 result, where a corpus with no
#: hard negatives scored 100% and meant the opposite of what it looked like.
#: The shipped path is looser still (it falls back to an UNFIELDED search
#: that is not artist-scoped), so this precision is an upper bound. The
#: sweep is authoritative on the reach curve and weak on precision, which is
#: why 5 -- the tightest point at maximum reach -- and not 10.
#:
#: This is NOT section 5.7's containment tolerance and must never share a
#: constant with it: that one compares a whole tracklist against a candidate
#: release, this one matches a single track against a search hit. Different
#: questions, different populations, and conflating them produced a
#: contradiction in an earlier draft of the spec. **They now hold the same
#: value, 5, having been swept independently on different corpora -- that
#: coincidence is not evidence and is not a reason to merge them.**
BRIDGE_DURATION_TOLERANCE_S = 5

#: Suffix words that mark a remix/edit tail rather than part of the title.
#: The measured failure mode: nearly every playlist miss was one of these.
#:
#: PUBLIC because sync's `_SONG_VARIANT_TAIL` builds on the same vocabulary —
#: the two used to answer "is this hyphen a version tail?" differently, and
#: the loose one decided which album got marked wanted. Widen this list only
#: for the Deezer search this module serves; sync keeps its own additions
#: separately so a change made for one cannot silently retune the other.
MIX_TAIL_WORDS = (
    "mix", "remix", "edit", "version", "remaster", "remastered", "dub",
    "instrumental", "extended", "rework", "bootleg", "vip", "reprise",
)

#: Matches " - <anything without a hyphen> <tail word>" at the end. Requiring
#: a KNOWN tail word is what keeps "Wolf - Man" intact: a bare hyphen is not
#: evidence of a remix, and stripping on one would mangle real titles.
_MIX_TAIL_RE = re.compile(
    r"\s+-\s+[^-]*\b(?:" + "|".join(re.escape(w) for w in MIX_TAIL_WORDS)
    + r")\b\s*$",
    re.IGNORECASE,
)

_VA_NAMES = {
    "various artists", "various", "va", "v.a.", "verschiedene",
    "various artist", "compilation",
}


def normalize_query_title(title: Optional[str]) -> str:
    """Strip a trailing ' - ... Mix/Remix/Edit/Version' tail.

    Deezer's search matches the plain recording title far more often than the
    decorated one, and the decoration is where the measured misses were.
    Never strips to nothing: a title that is *only* a tail word is returned
    unchanged, because searching for an empty string finds everything.
    """
    if not title:
        return ""
    stripped = _MIX_TAIL_RE.sub("", title).strip()
    return stripped or title.strip()


def title_variants(title: Optional[str]) -> list[str]:
    """Query spellings to try, most specific first.

    The full title first: when it matches, it is the better match. The
    stripped form second, which is what rescues the remix/edit misses.
    """
    variants: list[str] = []
    for candidate in ((title or "").strip(), normalize_query_title(title)):
        if candidate and candidate not in variants:
            variants.append(candidate)
    return variants


def accept_candidate(
    want_seconds: Optional[int],
    got_seconds: Optional[int],
    *,
    tolerance: Optional[int] = None,
) -> bool:
    """True when two durations are close enough to be the same recording.

    Duration is the guard that keeps this a countable threshold rather than a
    name judgement: two artists with a same-titled track rarely agree within
    a couple of seconds. A missing or zero duration is therefore never an
    acceptance -- without it there is no threshold left to apply.
    """
    try:
        want = int(want_seconds or 0)
        got = int(got_seconds or 0)
    except (TypeError, ValueError):
        return False
    if want <= 0 or got <= 0:
        return False
    limit = BRIDGE_DURATION_TOLERANCE_S if tolerance is None else int(tolerance)
    return abs(want - got) <= limit


def is_various_artists(name: Optional[str]) -> bool:
    """A compilation credit must never be searched by artist (5.8 trap 1).

    It resolves to "Various Artists" or an arbitrary contributor, so a hit
    argues for an artist who merely appeared on the record.
    """
    return (name or "").strip().lower() in _VA_NAMES


def is_usable_track(track: dict) -> bool:
    """Whether the bridge should spend a request on this track at all.

    A track with no duration cannot pass `accept_candidate`, so searching for
    it buys nothing; a Various Artists credit would argue for the wrong act.
    Filtering here keeps the request budget on tracks that could actually
    resolve.
    """
    if not isinstance(track, dict):
        return False
    title = (track.get("title") or "").strip()
    artist = (track.get("artist") or "").strip()
    if not title or not artist:
        return False
    if is_various_artists(artist):
        return False
    try:
        return int(track.get("duration_s") or 0) > 0
    except (TypeError, ValueError):
        return False
