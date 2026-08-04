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
