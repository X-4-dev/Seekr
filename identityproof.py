"""identityproof.py - prove an artist id against a reference set.

    Never ask a source "who is the artist called X?"
    Ask "which artist id's catalogue matches the releases I can already
    attribute to this artist?"

Pure: no IO, no network, no DB. sync.py fetches; this decides. That split is
what makes the refusal paths cheap to test, and the refusal paths are the
design -- accepting only on positive proof is the inversion that stops
discographies mixing.

Every decision is a threshold on something countable: identifiers matched,
tracks matched, seconds of duration difference. No scores, no rankings, no
probabilities.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

PROVED = "proved"
PROVISIONAL = "provisional"
REFUSED = "refused"


@dataclass
class Candidate:
    """One artist id under consideration, and what argues for it.

    `evidence` holds DISTINCT keys. Asking the same ISRC twice is one fact
    asked twice; counting it as two would let a single release satisfy R9's
    two-release corroboration, which is the whole guard.
    """
    source: str
    artist_id: str
    stage: str
    evidence: list[str] = field(default_factory=list)

    def add(self, key: str) -> None:
        if key and key not in self.evidence:
            self.evidence.append(key)

    @property
    def corroboration(self) -> int:
        return len(self.evidence)


@dataclass
class Verdict:
    status: str
    source: Optional[str] = None
    artist_id: Optional[str] = None
    stage: Optional[str] = None
    key: Optional[str] = None
    evidence: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def is_proved(self) -> bool:
        return self.status == PROVED


def refuse(reason: str) -> Verdict:
    """Silence means NO. This inverts today's default, where
    `_resolve_distinct` accepts the top name hit unless an existing row
    provably contradicts it."""
    return Verdict(status=REFUSED, reason=reason)


# ---------------------------------------------------------------------------
# Stage 0 - the reference set already names an id
# ---------------------------------------------------------------------------


def _releases(reference_set: Optional[dict]) -> list[dict]:
    if not reference_set:
        return []
    return [r for r in (reference_set.get("releases") or [])
            if isinstance(r, dict)]


def release_key(release: dict) -> str:
    """A stable, human-readable name for what a release contributes.

    Used as the evidence key, so it must differ between two genuinely
    different releases and be identical for the same one asked twice. The
    second half is what makes corroboration count releases rather than
    lookups: one record tagged twice -- a duplicate folder, a CD and a vinyl
    rip -- must not prove an id on its own.
    """
    for field_name in ("isrc", "barcode", "release_id", "release_group_id"):
        value = release.get(field_name)
        if value:
            return f"{field_name}:{value}"
    catno, label = release.get("catalognum"), release.get("label")
    if catno and label:
        return f"catno:{label}/{catno}"
    return f"title:{release.get('title') or '?'}"


def stage0(reference_set: Optional[dict],
           target_source: str) -> Optional[Candidate]:
    """The reference set already names an id in the target's namespace.

    Costs nothing: a supplied MBID, or the owned folder's own artist id from
    the namespace beets tagged it in. Still subject to Stage 2 -- a tag can
    be wrong, and nothing here is exempt from corroboration.

    A release whose `source` is unset is skipped rather than guessed. A3
    leaves it unset for a numeric artist id because numeric means Deezer OR
    Discogs and the tag does not say which; assuming one would attach an id
    from the wrong namespace, which is the defect this project exists to fix.
    """
    seen: dict[str, Candidate] = {}
    for release in _releases(reference_set):
        if release.get("source") != target_source:
            continue
        artist_id = release.get("artist_id")
        if not artist_id:
            continue
        candidate = seen.setdefault(
            str(artist_id),
            Candidate(source=target_source, artist_id=str(artist_id),
                      stage="stage0"),
        )
        candidate.add(release_key(release))

    if len(seen) != 1:
        # Zero: nothing to go on. Two or more: a collaboration or a mis-tag,
        # and either way not proof of ONE identity.
        return None
    return next(iter(seen.values()))


# ---------------------------------------------------------------------------
# Stage 2 - corroboration, and the verdict
# ---------------------------------------------------------------------------

#: Independent reference releases required to PROVE an id (R9).
#:
#: Two, because a single lookup is a hypothesis (rule 5). Measured: when two
#: Stage 1 lookups both answer they agree 93.5% of the time on Deezer and
#: 100% on MusicBrainz -- but both answer only 77% of the time, which is why
#: one release yields PROVISIONAL rather than a refusal. Quarantining a
#: provisional catalogue keeps it downloadable (D4); refusing would trade
#: completeness for safety, which section 0.3 forbids.
MIN_CORROBORATION = 2


def collect(answers: list) -> list:
    """Fold (source, artist_id, evidence_key, stage) tuples into Candidates.

    The caller does the fetching and hands the answers here; one artist id
    answering several different keys accumulates them, which is exactly what
    corroboration counts.

    Ids are keyed as STRINGS. Deezer answers with an int, stage 1b parses an
    int out of a URL, and stage 0 reads a string off a tag -- so 27 and "27"
    arriving from two routes would otherwise look like the two-candidate
    collision that refuses, and the best-evidenced artists would be the ones
    that failed.
    """
    by_id: dict[str, Candidate] = {}
    for source, artist_id, key, stage in answers:
        if not artist_id:
            continue
        candidate = by_id.setdefault(
            str(artist_id),
            Candidate(source=source, artist_id=str(artist_id), stage=stage),
        )
        candidate.add(key)
    return list(by_id.values())


def corroborate(candidates: list) -> Verdict:
    """Turn accumulated candidates into a verdict (Stage 2).

    Accept only on positive proof. This inverts today's default, where
    `_resolve_distinct` accepts the top name hit unless an existing row
    provably contradicts it -- silence means yes. Here silence means no.
    """
    ranked = sorted(candidates, key=lambda c: c.corroboration, reverse=True)
    if not ranked:
        return refuse("no candidate answered")

    leader = ranked[0]
    rivals = ranked[1:]

    if leader.corroboration < MIN_CORROBORATION:
        if rivals:
            # Two ids, one lookup each. Nothing LEADS, so there is nothing to
            # be provisional about: returning ranked[0] would be a silent pick
            # decided by sort order, which is the one thing this module exists
            # to refuse. A tie is not weak evidence for the first element, it
            # is evidence against both.
            return refuse(
                "no candidate is corroborated and none leads: "
                + ", ".join(f"{c.source}:{c.artist_id}" for c in ranked)
            )
        # One release. Not proof -- but not nothing either: its catalogue is
        # fetched and quarantined so it stays visible and wantable while
        # contributing no evidence to any identity decision (D4, 5.11).
        return Verdict(
            status=PROVISIONAL, source=leader.source,
            artist_id=leader.artist_id, stage=leader.stage,
            key=leader.evidence[0] if leader.evidence else None,
            evidence=list(leader.evidence),
            reason="only one reference release resolved to this id",
        )

    corroborated_rivals = [r for r in rivals
                           if r.corroboration >= MIN_CORROBORATION]
    if corroborated_rivals:
        # Two ids both corroborated. Measured for real: Deezer holds two
        # artist ids for Gustavo Santaolalla. Never pick silently -- the
        # caller decides whether this is R15's two artists or a dedupe
        # question. Both ids are named because Task 8 counts this population
        # out of the log.
        return refuse(
            "two candidates are corroborated: "
            + ", ".join(f"{c.source}:{c.artist_id}"
                        for c in [leader, *corroborated_rivals])
        )

    return Verdict(
        status=PROVED, source=leader.source, artist_id=leader.artist_id,
        stage=leader.stage, key=leader.evidence[0],
        evidence=list(leader.evidence),
    )
