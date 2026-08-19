"""artistresolve.py - deciding which same-named MusicBrainz entity is this artist.

`MusicBrainzClient.resolve_artist` answers a name search by returning
`max(exact, key=score)` - the most *popular* entity whose name matches exactly.
MusicBrainz deliberately holds distinct entities of the same name, so whenever
more than one exact match exists that answer is a coin flip between real
artists. Attaching the loser's id to a row both splits one artist across two
rows and steals the id from the artist it belongs to, which is how the
library came to hold 73 overlapping same-named groups — a census taken by
`db.duplicate_artist_candidates`, a candidate builder B5 of the provenance
work has since retired.

This module decides the tie the only way a name cannot: by catalogue. That is
one step earlier than judging two existing rows to be one artist, and it is
the step that survives: comparing two Seekr rows to each other is forbidden by
§0.5 rule 6 of the provenance spec, while proving one MB entity *is* this
artist against its own catalogue is not.

Pure - it only counts and compares sets - so sync.py, the tests, and any later
caller share one definition of the rule. The IO (searching, probing release
groups) lives in sync.py; `matching.normalize_title` is applied by the caller,
never here — the retired `duplicate_artist_candidates` normalized outside the
module too, and that agreement is why the 73-group census and this module's
rule could be read against each other at all.
"""

from __future__ import annotations

from typing import AbstractSet, Mapping, Optional

# Where a cross-reference id came from, persisted per column by migration 023.
# A guess and a fact are not interchangeable: sync's _resolve_distinct and
# add_and_sync_artist's authoritative_mb_id both grant an mb_id the power to
# decide which sibling ids are attached, and only a fact should carry it.
ORIGIN_SUPPLIED = "supplied"   # the caller gave it to us
ORIGIN_NAME = "name"           # resolved from a name search — a guess
ORIGIN_OVERLAP = "overlap"     # confirmed by catalogue overlap. TWO paths
                               # write it: the MB namesake resolve (name
                               # search, then overlap picks) and A5 stage
                               # 2b (evidence produced a TIE, then overlap
                               # broke it -- no name search involved).

#: An id proved against a reference set (A5): two independent reference
#: releases resolved to it. Distinct from 'overlap', the older
#: catalogue-overlap rule for MBIDs only, and from 'supplied', which asserts a
#: caller was handed the id. 'proved' says THIS system verified it — which is
#: why `main.CrossRefOrigin` deliberately does NOT offer it to API clients: a
#: caller claiming an id is proved is the guess-arriving-as-a-fact defect this
#: whole project exists to remove.
ORIGIN_PROVED = "proved"

#: An id ONE reference release resolved to (A5 stage 2). Attached so its
#: catalogue is fetched and stays wantable, but its provenance rows are
#: quarantined and it contributes no evidence to any later identity decision
#: (D4, spec §5.11). It must never be stamped 'proved': the origin column is
#: the only place a reader can tell a verified id from a hypothesis that was
#: worth fetching.
ORIGIN_PROVISIONAL = "provisional"

ORIGINS = (ORIGIN_SUPPLIED, ORIGIN_NAME, ORIGIN_OVERLAP,
           ORIGIN_PROVED, ORIGIN_PROVISIONAL)

# The origins that are evidence rather than assumption. `authoritative_mb_id`
# may only be drawn from one of these — promoting a name-resolved guess is
# what let a coin flip decide a row's siblings.
#
# ORIGIN_PROVED belongs here by definition — two independent reference
# releases is strictly stronger evidence than the catalogue overlap that put
# ORIGIN_OVERLAP here. ORIGIN_PROVISIONAL deliberately does not: one release
# is a hypothesis worth fetching, and granting it the power to decide a row's
# other ids is exactly the promotion the 2026-08-01 ruling refused.
VERIFIED_ORIGINS = (ORIGIN_SUPPLIED, ORIGIN_OVERLAP, ORIGIN_PROVED)

#: The origins that are a GUESS, or no record of one at all -- B2′'s
#: population, and the one bucket A8 never re-examines.
#:
#: `None` is in here because migration 023 added the origin columns and
#: backfilled nothing behind them: every id attached before it reads NULL,
#: which is 99.7% of the library. Only 4 rows in production carry 'name',
#: all minted by the 2026-08-05 gate-on scan, so a filter testing for 'name'
#: alone examines 4 columns out of ~52,800 and returns empty (C121) -- and
#: empty reads as "no contamination found".
#:
#: NULL is not a fourth kind of evidence. It is the absence of the record,
#: and the honest reading of "we did not write down how this arrived" is
#: "we cannot call it a fact".
#:
#: Deliberately NOT closed by a backfill. A migration stamping 'name' on
#: these rows would make the narrow filter correct by inventing the very
#: fact the column exists to record: nothing now distinguishes an id the old
#: name search attached from one an importer was handed.
GUESS_ORIGINS = (ORIGIN_NAME, None)


def is_guess_origin(origin: Optional[str]) -> bool:
    """Did this column's id arrive as a guess, or with no record of how?

    One definition, shared by the shipped report gate and by the tool that
    drives it, so the population measured is the population the code means.
    """
    return origin in GUESS_ORIGINS


# Why a refusal happened, for the log line that is the only trace of an
# identity we declined to write.
REASON_CLEAR = "clear"
REASON_TIE = "tie"
REASON_NO_OVERLAP = "no_overlap"
REASON_NO_ANCHOR_TITLES = "no_anchor_titles"
REASON_NO_CANDIDATES = "no_candidates"


def narrow_by_punctuation(name: str, exact: list) -> list:
    """Drop candidates that only match `name` once punctuation is folded away.

    `matching.normalize_title` strips punctuation, so "OOMPH!" and "Oomph"
    fold to one string and MusicBrainz's two entities — a well-known German
    band and an obscure klezmer act — look like a coin flip. They are not:
    MusicBrainz spells them differently on purpose, and so did whoever asked
    for the artist. Measured on six real Last.fm tag imports, this was one
    refusal in four, and the only one where the artist meant was obvious.

    So when exactly ONE candidate also matches with punctuation intact, that
    one is the answer and the rest never really shared the name. Anything
    else is returned untouched: two survivors are still ambiguous, and zero
    means the punctuation tier says nothing, so the normalized verdict — and
    the full candidate list an operator needs — stands.

    Case is folded, punctuation is not. Case carries no information here (a
    feed's capitalisation is its own house style, and MusicBrainz's "EAR"
    vs "Ear" is not a claim that they are different names), whereas
    punctuation is a deliberate part of an artist's name. Matching the raw
    string instead would have picked MusicBrainz's lowercase 'ear' out of
    eight same-named entities purely because Last.fm happened to send the
    name in lowercase — an arbitrary detail deciding a real identity.
    """
    folded = (name or "").casefold().strip()
    strict = [c for c in exact
              if (c.get("name") or "").casefold().strip() == folded]
    return strict if len(strict) == 1 else exact


# A candidate with fewer release groups than this is not a rival, it is a
# fragment: a parody upload, a mashup account, a SiIvaGunner collaboration, a
# one-single local act that happens to share a name. Measured against 111 real
# ambiguous names, every genuinely-contested one had at least this many on both
# sides.
CATALOGUE_FLOOR = 3

# ...and even above the floor, a candidate is not a rival if the leader dwarfs
# it. "The Beatles" holds 1042 release groups; the 1960s doo-wop group of the
# same name holds 6. That is not a coin flip. Measured on the same 111 names,
# genuinely-contested pairs sat between 1.3x and 9x (Justice 85/63, Air 83/47,
# Steve Lacy 151/22, TWICE 117/13) while famous-name-versus-fragment sat above
# 12x. 8 splits that gap and keeps every close pair contested.
CATALOGUE_RATIO = 8

REASON_ONE_CATALOGUE = "one_catalogue"
REASON_RIVAL_CATALOGUES = "rival_catalogues"
REASON_NO_CATALOGUE = "no_catalogue"


def choose_by_catalogue_size(counts: Mapping[str, int]) -> tuple[Optional[str], dict]:
    """Pick the one same-named MB entity that is actually an artist.

    For the ANCHOR path, where `choose_by_overlap` cannot help: the artist is
    not in the library yet, and the importer supplied only a name, so there is
    no catalogue to overlap against. What there is, for one request each, is
    how much each candidate has *released* — and that separates a real artist
    from a namesake sharing nothing but the name.

    `counts` maps candidate MB id to its release-group count. Returns
    `(winner or None, evidence)`.

    A winner must clear `CATALOGUE_FLOOR` and beat every rival that also
    clears it by `CATALOGUE_RATIO`. Both conditions matter and neither alone
    is enough: a floor alone refuses "The Beatles" (1042) because a doo-wop
    group of the same name has 6, and a ratio alone lets a 4-release artist
    beat a 0-release one on no evidence at all.

    Refusing when two real catalogues are in contention is the point, not a
    shortfall. Two artists genuinely share that name; picking one by size
    would be the coin flip this module exists to stop, and the operator can
    add either — or both — by MBID once told.
    """
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    # Which of the losers are artists in their own right rather than parody
    # uploads. Reported even when a winner is found: the caller imports one
    # entity and the operator hears nothing about the others, so a real
    # same-named artist would be passed over in silence — and knowing they
    # exist is the whole point of holding two of them apart. Filled in once
    # the winner is known, below.
    evidence = {"counts": dict(counts), "winner": None,
                "notable_rivals": [], "reason": REASON_ONE_CATALOGUE}

    def refuse(reason: str) -> tuple[Optional[str], dict]:
        evidence["reason"] = reason
        return None, evidence

    if not ranked or ranked[0][1] < CATALOGUE_FLOOR:
        # Nobody has released anything worth the name — including the case
        # where every probe failed and returned 0. No evidence is not a tie.
        return refuse(REASON_NO_CATALOGUE)

    leader_id, leader = ranked[0]
    rivals = [n for _, n in ranked[1:] if n >= CATALOGUE_FLOOR]
    if rivals and leader < CATALOGUE_RATIO * rivals[0]:
        return refuse(REASON_RIVAL_CATALOGUES)

    evidence["winner"] = leader_id
    evidence["notable_rivals"] = [
        mb_id for mb_id, n in ranked[1:] if n >= CATALOGUE_FLOOR
    ]
    return leader_id, evidence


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
