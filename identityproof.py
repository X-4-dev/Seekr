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
