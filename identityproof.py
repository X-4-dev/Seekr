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

#: Stage 2b decided it: the candidate's CATALOGUE contains releases the
#: reference set already attributes to this artist, and no rival matched as
#: many. Carried on the verdict's `stage` rather than as a fourth status,
#: because the three statuses answer "attach and trust / attach and
#: quarantine / do not attach" and overlap is the first of those. What it must
#: NOT be is `proved` -- that word means two independent reference releases
#: resolved to the id, and `artistresolve` keeps the two origins apart on
#: purpose (ORIGIN_OVERLAP vs ORIGIN_PROVED).
STAGE_OVERLAP = "overlap"

#: Stage 3: the SAME evidence class as STAGE_OVERLAP -- the candidate's
#: catalogue contains a release we already attribute here -- established at a
#: higher resolution, by comparing our tracklist against theirs rather than
#: their titles against ours. It therefore maps to the same ORIGIN_OVERLAP:
#: inventing a fourth origin would need a migration and would split one
#: evidence class across two column values, which is the thing
#: `_origin_for`'s docstring warns about from the other direction. The STAGE
#: is what distinguishes them, and it is what the census and the logs read.
STAGE_TRACKLIST = "tracklist"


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

    @property
    def is_overlap(self) -> bool:
        """Decided by catalogue overlap rather than by corroboration.

        Read by `sync._origin_for` to stamp ORIGIN_OVERLAP, and by
        `add_and_sync_artist` to keep such ids OUT of `proved_ids` -- which
        feeds `proved_collisions`, the table whose whole purpose is to make
        the A5-proved population countable so R20-vs-A9 can be settled from
        data. Filling it with a different kind of evidence would corrupt the
        one number that decision rests on.
        """
        return (self.status == PROVED
                and self.stage in (STAGE_OVERLAP, STAGE_TRACKLIST))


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


# ---------------------------------------------------------------------------
# Stage 2b - break a tie by catalogue overlap (spec 5.7.2, level 1)
# ---------------------------------------------------------------------------


def tracklist_verdict(source: str, winner_id: str, title: str,
                      matched: int, of: int) -> Verdict:
    """A tie broken at level 3: our tracklist found in their catalogue.

    Reached only where level 1 tied -- both candidates hold a release with one
    of our titles, so titles cannot discriminate and something else must. The
    evidence names the record that decided and how much of it agreed, because
    an acceptance writes an id and nothing else.

    `is_overlap` is deliberately True: this is the same question level 1 asks,
    answered better, and `sync._origin_for` stamps both ORIGIN_OVERLAP.
    """
    return Verdict(
        status=PROVED, source=source, artist_id=str(winner_id),
        stage=STAGE_TRACKLIST,
        key=f"tracklist:{winner_id}",
        evidence=[f"tracklist:{title}={matched}/{of} tracks"],
    )


def overlap_verdict(source: str, winner_id: str, overlaps: dict) -> Verdict:
    """A tie broken by catalogue overlap, as a Verdict.

    The DECISION is not made here -- `artistresolve.choose_by_overlap` makes
    it, and has since before A5, because it is the same question with the same
    strict-win rule and a second implementation would drift from it. This only
    dresses the answer.

    The evidence string names every candidate and its overlap count, not just
    the winner: an acceptance writes an id and nothing else, so this is the
    only place a later reader can see what was rejected and by how much.
    """
    return Verdict(
        status=PROVED, source=source, artist_id=str(winner_id),
        stage=STAGE_OVERLAP,
        key=f"overlap:{winner_id}",
        evidence=[f"overlap={overlaps.get(str(winner_id), 0)}"] + [
            f"rival:{cid}=overlap {n}"
            for cid, n in sorted(overlaps.items())
            if str(cid) != str(winner_id)
        ],
    )


# ---------------------------------------------------------------------------
# Stage 3 - verify a name-generated candidate by its tracklist
# ---------------------------------------------------------------------------

#: Seconds of duration difference still treated as the same recording, when
#: comparing a whole TRACKLIST against a candidate's release.
#:
#: DERIVED BY P0.3, 2026-08-07 (was a guess of 3). 340 labelled release
#: pairs, three negative classes, `tools/probe_p03_thresholds.py`.
#:
#: Chosen by sweeping 1/2/3/5/10s and reading EVERY false positive by hand.
#: Up to and including 5s every false positive is a corpus mislabel -- two of
#: them, `Trailerhead: Nu Epiq` against 'Nu Epiq' by Trailerhead, and
#: `Hangable Auto Bulb EP` against Aphex Twin's 'Hangable Auto Bulb', both
#: the same record under a different credit. **At 10s the first genuine error
#: appears**: `The Blues And The Abstract Truth` matched to another artist's
#: record of the same name. So 5 is the loosest setting with no real false
#: positive, and it is not free to be tighter -- 1s costs 9 true matches out
#: of 74, most of them Discogs, whose durations arrive as rounded "m:ss".
#:
#: This is NOT trackbridge.BRIDGE_DURATION_TOLERANCE_S. That one matches a
#: single track against a search hit; this compares a tracklist against a
#: release. Different questions, different populations -- they must never
#: share a constant (5.7), and they no longer share a value either.
TRACK_DURATION_TOLERANCE_S = 5

#: Share of OUR COMPARABLE tracks that must appear in the candidate's
#: release. Containment, not equality: a reissue legitimately carries bonus
#: tracks and our folder can be missing one.
#:
#: DERIVED BY P0.3 (was a guess of 0.6). At 0.70 with the floor below there
#: is no genuine false positive on the corpus and recall is 60.8%; 0.60 and
#: 0.50 each let a real one through, and 0.80 upward only costs matches.
MIN_TRACKLIST_CONTAINMENT = 0.70

#: Below this, a tracklist match is not evidence. 10,829 owned albums have
#: two tracks or fewer, and a one-track "tracklist" agreeing proves almost
#: nothing.
#:
#: DERIVED BY P0.3, and **this is the constant the guess got wrong**. The
#: boundary is sharp and it does not move with the other two: at a floor of
#: 5 or 6 the corpus yields ZERO genuine false positives at every containment
#: from 0.70 up, and at 3 or 4 a real one leaks through at every one of them.
#: Three tracks agreeing is not a tracklist agreeing.
MIN_TRACKS_TO_COMPARE = 5


def _norm_title(value: Optional[str]) -> str:
    return " ".join((value or "").strip().lower().split())


def _durationed(tracks: list) -> list[tuple[str, int]]:
    """(normalized title, duration) for tracks carrying both.

    A track missing either half cannot participate: without a duration the
    comparison is title-only, which is a name judgement wearing a tracklist's
    clothes.
    """
    out: list[tuple[str, int]] = []
    for track in tracks or []:
        if not isinstance(track, dict):
            continue
        duration = track.get("duration_s")
        title = _norm_title(track.get("title"))
        if not duration or not title:
            continue
        try:
            out.append((title, int(duration)))
        except (TypeError, ValueError):
            continue
    return out


def tracklists_agree(ours: list, theirs: list) -> bool:
    """Does the candidate's release contain enough of our tracks?

    Title AND duration together. Durations are the workhorse: two artists
    with a same-titled track rarely agree within a couple of seconds, and a
    title-only comparison is a name judgement wearing a tracklist's clothes.

    Containment is measured over the tracks that COULD be compared, not over
    everything we hold. A folder where half the files lost their length tags
    would otherwise fail against its own correct release -- which judges our
    tagger rather than the candidate. The floor moves onto that same
    comparable set, so a 12-track folder with two usable durations still
    refuses; the guard exists for exactly that case.
    """
    ours_index = _durationed(ours)
    theirs_index = _durationed(theirs)
    if len(ours_index) < MIN_TRACKS_TO_COMPARE or not theirs_index:
        return False

    matched = sum(
        1 for title, duration in ours_index
        if any(title == other_title
               and abs(duration - other_duration) <= TRACK_DURATION_TOLERANCE_S
               for other_title, other_duration in theirs_index)
    )
    return (matched / len(ours_index)) >= MIN_TRACKLIST_CONTAINMENT


def verify_candidate(candidate: Candidate, reference_tracks: list,
                     candidate_tracks: list) -> bool:
    """Stage 3's decision for ONE candidate. A decisive tracklist match
    promotes it; anything less leaves it where it was.

    Note what this does NOT do: it never compares names to break a tie, and
    it never returns "the best" candidate. The caller collects the ones that
    pass and hands them to `corroborate`, which refuses when two survive.
    """
    return tracklists_agree(reference_tracks, candidate_tracks)


def tracks_from_release(release: dict) -> list[dict]:
    """A reference-set release's parallel title/duration lists, as tracks.

    referenceset.normalize stores `track_titles[]` and `track_durations[]`
    side by side and guarantees they line up or that neither survives, so
    zipping them is safe here and only here. tracklists_agree wants one dict
    per track because a candidate's release arrives that way, and having the
    conversion in one named place stops each caller inventing its own -- a
    pairing that slipped by one index would compare real titles against real
    durations belonging to other tracks, and agree with nothing at all.
    """
    if not isinstance(release, dict):
        return []
    titles = release.get("track_titles") or []
    durations = release.get("track_durations") or []
    return [{"title": title, "duration_s": duration}
            for title, duration in zip(titles, durations)]
