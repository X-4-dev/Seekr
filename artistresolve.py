"""artistresolve.py - deciding which same-named MusicBrainz entity is this artist.

`MusicBrainzClient.resolve_artist` answers a name search by returning
`max(exact, key=score)` - the most *popular* entity whose name matches exactly.
MusicBrainz deliberately holds distinct entities of the same name, so whenever
more than one exact match exists that answer is a coin flip between real
artists. Attaching the loser's id to a row both splits one artist across two
rows and steals the id from the artist it belongs to, which is how
`db.duplicate_artist_candidates` came to have 73 overlapping groups to offer.

This module decides the tie the only way a name cannot: by catalogue. It is the
same evidence `artistmerge` uses to judge that two rows are one artist, applied
one step earlier to judge that one MB entity *is* this artist.

Pure - it only counts and compares sets - so sync.py, the tests, and any later
caller share one definition of the rule. The IO (searching, probing release
groups) lives in sync.py; `matching.normalize_title` is applied by the caller,
never here, so this module agrees with `duplicate_artist_candidates`, which
also normalizes outside.
"""

from __future__ import annotations

from typing import AbstractSet, Mapping, Optional

# Where a cross-reference id came from, persisted per column by migration 023.
# A guess and a fact are not interchangeable: sync's _resolve_distinct and
# add_and_sync_artist's authoritative_mb_id both grant an mb_id the power to
# decide which sibling ids are attached, and only a fact should carry it.
ORIGIN_SUPPLIED = "supplied"   # the caller gave it to us
ORIGIN_NAME = "name"           # resolved from a name search — a guess
ORIGIN_OVERLAP = "overlap"     # name-resolved, then confirmed by catalogue
ORIGINS = (ORIGIN_SUPPLIED, ORIGIN_NAME, ORIGIN_OVERLAP)

# The origins that are evidence rather than assumption. `authoritative_mb_id`
# may only be drawn from one of these — promoting a name-resolved guess is
# what let a coin flip decide a row's siblings.
VERIFIED_ORIGINS = (ORIGIN_SUPPLIED, ORIGIN_OVERLAP)


# Why a refusal happened, for the log line that is the only trace of an
# identity we declined to write.
REASON_CLEAR = "clear"
REASON_TIE = "tie"
REASON_NO_OVERLAP = "no_overlap"
REASON_NO_ANCHOR_TITLES = "no_anchor_titles"
REASON_NO_CANDIDATES = "no_candidates"


def choose_by_overlap(
    anchor_titles: AbstractSet[str],
    candidate_titles: Mapping[str, AbstractSet[str]],
) -> tuple[Optional[str], dict]:
    """Pick the candidate MB artist whose catalogue overlaps the anchor's.

    `anchor_titles` are the normalized release titles already known for the
    artist from the source it is anchored on; `candidate_titles` maps each
    ambiguous MB artist id to its normalized release-group titles.

    Returns `(winning_mb_id or None, evidence)`. `evidence` carries the
    per-candidate overlap counts and a reason, so the caller can log why it
    chose or refused - a refusal writes nothing, so the log is the only record
    that a decision was made at all.

    A winner must overlap by at least one title AND beat every other candidate
    *strictly*. A tie is not weak evidence, it is no evidence: two distinct
    artists sharing a generic title ("Greatest Hits", a self-titled record) is
    precisely the case that must not resolve. The sibling artist-merge branch
    shipped that exact bug once (b6498b9, shared titles counted across
    unrelated name groups turning straight into a false "likely"), so it is a
    known trap rather than a hypothetical.
    """
    overlaps = {
        mb_id: len(anchor_titles & set(titles))
        for mb_id, titles in candidate_titles.items()
    }
    evidence = {"overlaps": overlaps, "winner": None, "reason": REASON_CLEAR}

    def refuse(reason: str) -> tuple[Optional[str], dict]:
        evidence["reason"] = reason
        return None, evidence

    if not overlaps:
        return refuse(REASON_NO_CANDIDATES)
    # Reported separately from "no_overlap": every count is 0 either way, but
    # an anchor with no titles means the evidence was never gathered (an empty
    # catalogue, or a probe that failed), not that the candidates were tested
    # and found wanting. Only the second says anything about the candidates.
    if not anchor_titles:
        return refuse(REASON_NO_ANCHOR_TITLES)

    ranked = sorted(overlaps.values(), reverse=True)
    best = ranked[0]
    if best == 0:
        return refuse(REASON_NO_OVERLAP)
    if len(ranked) > 1 and ranked[1] == best:
        return refuse(REASON_TIE)

    winner = next(m for m, n in overlaps.items() if n == best)
    evidence["winner"] = winner
    return winner, evidence
