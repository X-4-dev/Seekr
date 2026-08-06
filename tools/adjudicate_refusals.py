#!/usr/bin/env python3
"""What did A5's refusals cost, and what did they save?

The gate's trade has only ever been quantified on one side. C57/C58 measured
what it removes — 11.6% of Deezer-sourced unowned albums sit on a wrong-id row.
`probe_verdict_distribution.py` measured how often it refuses. Neither says
whether a refused id was the RIGHT artist, and so neither says how much correct
discography a refusal throws away.

This answers it, offline and free, because the counterfactual is already in the
database: every one of the 18,252 production rows was added BEFORE the gate, so
the id a refusal withholds is the id the row already holds.

## The test, and why it is not the name

Both artist pages carry the same name — that is how the wrong one got picked.
The decisive question is whether the held id's CATALOGUE contains releases we
can already attribute to this artist.

Seekr has asked that of every row already. `_collect_deezer` (sync.py:335) puts
`deezer_album_id` on the album rows it produces and `_collect_discogs`
(sync.py:302) puts `discogs_master_id`/`discogs_release_id` on its own; the
matcher then binds an owned folder to whichever row it matches. So an OWNED
album carrying that source's album id IS the source's catalogue meeting a
folder we own — the C57/C58 hand-check, already performed, 76,902 times.

An UNOWNED album carrying the id proves nothing: the whole unowned catalogue
arrived through that id. Counting it would let every id prove itself.

## Two sizes, and only one is the loss

    gross     unowned albums under the row carrying that source's id
    marginal  unowned albums NO other source supplies

A refusal only removes the marginal ones from the discography; the rest arrive
from MusicBrainz anyway. Gross is reported because it is the figure C57/C58
used, and mixing the two would make this incomparable with them.

## The control, and the calibration

C58's positive control fired on 5 of 25: if MB's own id does not overlap the
reference either, the titles cannot discriminate and the case proves nothing.
Its offline form is `owned_mb_linked` — a row whose owned albums carry no MB
release-group id was never matched to any catalogue, so the absence of a Deezer
link says nothing about the Deezer id.

Beyond the per-case control, `--calibrate` measures the instrument itself
against MusicBrainz's published url-rels (`mb_urlrels.json`, the anchor from
C57/C58 that our name search had no hand in): among rows whose held id AGREES
with MB's, how often does the owned-link signal wrongly say "wrong"? Among rows
that DISAGREE — 95% hand-confirmed contamination — how often does it wrongly
say "right"? Quote no adjudication figure without those two.

## Usage

    ./.venv/Scripts/python.exe tools/adjudicate_refusals.py --calibrate
    ./.venv/Scripts/python.exe tools/adjudicate_refusals.py \\
        --verdicts import-diagnostics/verdict-census.jsonl

Read-only on both databases. `beets-diagnostics/` is gitignored production
data and must never be force-added.
"""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path


def _force_utf8_stdout() -> None:
    """Re-wrap stdout as UTF-8, for the half of this library that is
    unprintable on a cp1252 console.

    Called from `main()`, NOT at import. At import it replaces the
    interpreter's stdout for whatever else is running in the process — which
    made 33 unrelated tests fail with "I/O operation on closed file" the
    moment a test module imported this one, because the discarded wrapper
    closes the buffer the rest of the suite was still printing to.
    """
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                      errors="replace", line_buffering=True)


TARGETS = ("deezer", "discogs")

#: The album columns each source stamps on the rows it produces. Discogs has
#: two because a standalone release has no master (sync.py:293), and reading
#: only `discogs_release_id` finds 19 owned albums of 76,902 instead of 46,020.
_SOURCE_ALBUM_IDS = {
    "deezer": ("deezer_album_id",),
    "discogs": ("discogs_master_id", "discogs_release_id"),
}

_ARTIST_ID_COLUMN = {"deezer": "deezer_id", "discogs": "discogs_id"}


@dataclass
class Facts:
    """Everything the adjudication reads, kept separate from the reading so
    the decision is testable without a database."""
    artist_id: int
    source: str
    held_id: object = None
    owned_total: int = 0
    owned_linked: int = 0
    owned_mb_linked: int = 0
    gross_unowned: int = 0
    marginal_unowned: int = 0


def _any_of(columns) -> str:
    return " OR ".join(f"{c} IS NOT NULL" for c in columns)


def _none_of(columns) -> str:
    return " AND ".join(f"{c} IS NULL" for c in columns)


def catalogue_facts(conn, artist_id: int, source: str) -> Facts:
    """Count what the row owns, what links, and what rides on the held id."""
    mine = _SOURCE_ALBUM_IDS[source]
    others = [c for s, cols in _SOURCE_ALBUM_IDS.items() if s != source
              for c in cols] + ["mb_release_group_id"]

    row = conn.execute(f"""
        SELECT
          SUM(owned = 1)                                        AS owned_total,
          SUM(owned = 1 AND ({_any_of(mine)}))                  AS owned_linked,
          SUM(owned = 1 AND mb_release_group_id IS NOT NULL)    AS owned_mb,
          SUM(owned = 0 AND ({_any_of(mine)}))                  AS gross,
          SUM(owned = 0 AND ({_any_of(mine)})
                        AND ({_none_of(others)}))               AS marginal
          FROM albums WHERE artist_id = ?""", (artist_id,)).fetchone()

    held = conn.execute(
        f"SELECT {_ARTIST_ID_COLUMN[source]} FROM artists WHERE id = ?",
        (artist_id,)).fetchone()

    return Facts(
        artist_id=artist_id,
        source=source,
        held_id=held[0] if held else None,
        owned_total=row["owned_total"] or 0,
        owned_linked=row["owned_linked"] or 0,
        owned_mb_linked=row["owned_mb"] or 0,
        gross_unowned=row["gross"] or 0,
        marginal_unowned=row["marginal"] or 0,
    )


def adjudicate(facts: Facts) -> str:
    """Is the held id this artist's?

    The control runs BEFORE the verdict, because a case that cannot be decided
    must not fall through into `id_is_wrong` — that is exactly how a 5-of-25
    undecidable rate would have been published as contamination.

    ONE control, not two. A separate `owned_total == 0` branch was written
    first and is unreachable: `owned_mb_linked` counts a subset of the owned
    albums, so a row owning nothing already has zero of them. A mutation test
    caught it surviving — the branch could not be made to fail — which is
    what a redundant guard looks like from the outside.
    """
    if facts.held_id in (None, "", 0):
        return "no_id_held"
    if facts.owned_mb_linked == 0:
        # C58's positive control, offline: if not one owned album was matched
        # to a MusicBrainz release group either, this row's owned side never
        # met any catalogue, and the absence of a Deezer link says nothing.
        # Covers owning nothing at all, for the reason in the docstring.
        return "undecidable"
    return "id_is_right" if facts.owned_linked else "id_is_wrong"


def seekr_rows_for_mb(conn, mb_id: str) -> list:
    """Every row holding this MBID, in id order.

    Returns a LIST, not a row: duplicate rows sharing an MBID are a known
    population (73 overlapping groups), and picking one silently is the
    guess this project exists to remove.
    """
    return [r[0] for r in conn.execute(
        "SELECT id FROM artists WHERE mb_id = ? ORDER BY id", (mb_id,))]


def owned_band(n: int) -> str:
    """How many albums the row owns, in the bands the calibration measured.

    Not cosmetic. The owned-link signal's error rate depends almost entirely
    on this: a CORRECT Discogs id is called wrong 19.1% of the time on a
    one-album row and 0% on a six-album row. The refused population is the
    tag-poor tail, which is concentrated in the weak bands, so a single flat
    correction applied across them understates the error by half.
    """
    if n <= 0:
        return "0"
    if n <= 2:
        return str(n)
    return "3-5" if n <= 5 else "6+"


BANDS = ("0", "1", "2", "3-5", "6+")


def calibration_bucket(held_id, mb_ids) -> str:
    """Where a row sits relative to MusicBrainz's published url-rels.

    Compared as STRINGS: Deezer answers with an int, the DB stores an int and
    a url-rel parses to a str, so 27 vs "27" would otherwise read as the
    disagreement it is not.

    MB publishing nothing is `mb_silent`, never a disagreement — silence is
    an absent editor link, not a wrong id, and folding it into DISAGREE is
    what would have inflated C57's 6.8% several-fold.
    """
    if held_id in (None, "", 0):
        return "absent"
    if not mb_ids:
        return "mb_silent"
    return "agree" if str(held_id) in {str(m) for m in mb_ids} else "disagree"


# ---------------------------------------------------------------------------
# reports
# ---------------------------------------------------------------------------

def calibrate(conn, urlrels: dict) -> dict:
    """The instrument's error rate, per source.

    `urlrels` maps MB artist id -> {"deezer": [...], "discogs": [...]}, as
    `probe_xref_agreement.py` wrote it.
    """
    out = {}
    for source in TARGETS:
        buckets = defaultdict(Counter)
        banded = defaultdict(Counter)
        for mb_id, rels in urlrels.items():
            for artist_id in seekr_rows_for_mb(conn, mb_id):
                facts = catalogue_facts(conn, artist_id, source)
                bucket = calibration_bucket(facts.held_id,
                                            rels.get(source) or [])
                call = adjudicate(facts)
                buckets[bucket][call] += 1
                banded[(bucket, owned_band(facts.owned_total))][call] += 1
        out[source] = {
            "overall": {k: dict(v) for k, v in buckets.items()},
            # Keyed "bucket|band" because JSON has no tuple keys and this file
            # is written out for anyone re-deriving the correction by hand.
            "by_band": {f"{b}|{n}": dict(v) for (b, n), v in banded.items()},
        }
    return out


def false_wrong_rate(cal_for_source: dict, band: str):
    """How often the signal calls a CORRECT id wrong, in one owned band.

    Measured on the `agree` stratum — rows whose held id matches MusicBrainz's
    published link — so it is the instrument's error, not the population's.
    Returns None where the stratum is empty rather than a zero: an unmeasured
    band must not silently read as a perfect one.
    """
    counts = cal_for_source.get("by_band", {}).get(f"agree|{band}", {})
    decided = counts.get("id_is_right", 0) + counts.get("id_is_wrong", 0)
    if not decided:
        return None
    return counts.get("id_is_wrong", 0) / decided


def overturn(proved_id, held_id) -> str:
    """Whether A5's verdict id is the one the ungated name search attached.

    Compared as strings for the reason `identityproof.collect` gives: Deezer
    answers int, the DB stores int, a url-rel parses to str, and 27 vs "27"
    would read as an overturn that never happened.
    """
    if proved_id in (None, "", 0):
        return "no_verdict"
    if held_id in (None, "", 0):
        return "fills"
    return "agrees" if str(proved_id) == str(held_id) else "overturns"


def correct_prevalence(observed_wrong: float, n: float,
                       sensitivity: float, leakage: float):
    """How many of `n` rows are TRULY wrong, given what the instrument said.

    The instrument is not an oracle and the raw `id_is_wrong` count is not a
    contamination count. Two measured error rates turn one into the other:

        sensitivity  s = P(says right | id IS right)   — the `agree` stratum
        leakage      h = P(says right | id is WRONG)   — the `disagree` stratum

        observed_wrong = (1-s)*T_right + (1-h)*T_wrong
        T_wrong        = (observed_wrong - (1-s)*n) / (s - h)

    Clamped to [0, n]: sampling noise can push the observation below the
    false-positive floor, and a negative contamination count is a rounding
    artefact rather than a finding. `None` when s == h, where the signal
    carries no information at all and the algebra divides by zero.
    """
    denominator = sensitivity - leakage
    if abs(denominator) < 1e-9:
        return None
    estimate = (observed_wrong - (1.0 - sensitivity) * n) / denominator
    return max(0.0, min(float(n), estimate))


def leakage_rate(cal_for_source: dict):
    """P(says right | id is wrong), from the `disagree` stratum.

    Not banded: the stratum is 16 rows on Deezer and 29 on Discogs, and
    splitting that four ways would produce four numbers made of noise.
    """
    counts = cal_for_source.get("overall", {}).get("disagree", {})
    decided = counts.get("id_is_right", 0) + counts.get("id_is_wrong", 0)
    if not decided:
        return None
    return counts.get("id_is_right", 0) / decided


def _load_verdicts(path: Path) -> list:
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if len(rows) == 1 and isinstance(rows[0], dict) and "rows" in rows[0]:
        return rows[0]["rows"]        # the pilot's single-object JSON
    return rows


def _print_calibration(cal: dict) -> None:
    print("=" * 74)
    print("CALIBRATION — the owned-link signal against MusicBrainz url-rels")
    print("=" * 74)
    for source, sections in cal.items():
        buckets = sections["overall"]
        print(f"\n  {source}")
        for bucket in ("agree", "disagree", "mb_silent", "absent"):
            counts = buckets.get(bucket)
            if not counts:
                continue
            total = sum(counts.values())
            decided = counts.get("id_is_right", 0) + counts.get("id_is_wrong", 0)
            right = counts.get("id_is_right", 0)
            share = f"{100.0*right/decided:5.1f}%" if decided else "    n/a"
            print(f"    {bucket:<10} n={total:<5} says-right {share} "
                  f"of {decided:<4} decided   {dict(counts)}")
        print("    false-wrong rate by owned albums "
              "(`agree` stratum — the correction to apply):")
        for band in BANDS:
            rate = false_wrong_rate(sections, band)
            counts = sections["by_band"].get(f"agree|{band}", {})
            n = counts.get("id_is_right", 0) + counts.get("id_is_wrong", 0)
            shown = "unmeasured" if rate is None else f"{100.0*rate:5.1f}%"
            print(f"      owned={band:<4} n={n:<5} {shown}")
    print("\n  Read: in `agree` (id presumed CORRECT) says-right is the "
          "signal's sensitivity —\n  its complement is contamination the "
          "instrument manufactures. In `disagree`\n  (95% hand-confirmed "
          "contamination) says-right is what it hides.")


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default="beets-diagnostics/seekr.db")
    p.add_argument("--urlrels",
                   default="test-environment/e2e-harness/mb_urlrels.json")
    p.add_argument("--verdicts",
                   default="import-diagnostics/verdict-census.jsonl")
    p.add_argument("--calibrate", action="store_true",
                   help="measure the instrument, then stop")
    p.add_argument("--out", default="import-diagnostics/refusal-adjudication.json")
    args = p.parse_args()
    _force_utf8_stdout()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA cache_size=-200000")

    cal = calibrate(conn, json.loads(
        Path(args.urlrels).read_text(encoding="utf-8")))
    _print_calibration(cal)
    if args.calibrate:
        return 0

    verdicts = _load_verdicts(Path(args.verdicts))
    print(f"\n{len(verdicts)} artists measured by the verdict probe\n")

    findings = []
    for row in verdicts:
        mb_id = row.get("mb_artist_id")
        if not mb_id:
            continue
        artist_ids = seekr_rows_for_mb(conn, mb_id)
        for source in TARGETS:
            status = row.get(source)
            if status not in ("refused", "provisional", "proved"):
                continue
            for artist_id in artist_ids:
                facts = catalogue_facts(conn, artist_id, source)
                findings.append({
                    "artist": row.get("artist"),
                    "mb_artist_id": mb_id,
                    "seekr_artist_id": artist_id,
                    "ambiguous_rows": len(artist_ids) > 1,
                    "source": source,
                    "verdict": status,
                    "refusal": row.get(f"{source}_refusal"),
                    "held_id": facts.held_id,
                    "verdict_id": row.get(f"{source}_artist_id"),
                    "overturn": overturn(row.get(f"{source}_artist_id"),
                                         facts.held_id),
                    "adjudication": adjudicate(facts),
                    "owned_total": facts.owned_total,
                    "owned_band": owned_band(facts.owned_total),
                    "owned_linked": facts.owned_linked,
                    "gross_unowned": facts.gross_unowned,
                    "marginal_unowned": facts.marginal_unowned,
                })

    report(findings)
    corrected_report(findings, cal)
    overturn_report(findings)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(
        json.dumps({"calibration": cal, "findings": findings},
                   indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nraw: {args.out}")
    return 0


def report(findings: list) -> None:
    print("=" * 74)
    print("WHAT EACH VERDICT COSTS — rows, and the unowned albums behind them")
    print("=" * 74)
    for source in TARGETS:
        print(f"\n  {source}")
        for verdict in ("refused", "provisional", "proved"):
            subset = [f for f in findings
                      if f["source"] == source and f["verdict"] == verdict]
            if not subset:
                continue
            print(f"    {verdict}  n={len(subset)}")
            for adjudication in ("id_is_right", "id_is_wrong", "undecidable",
                                 "no_id_held"):
                part = [f for f in subset
                        if f["adjudication"] == adjudication]
                if not part:
                    continue
                gross = sum(f["gross_unowned"] for f in part)
                marginal = sum(f["marginal_unowned"] for f in part)
                print(f"      {adjudication:<14} {len(part):>5} rows   "
                      f"gross {gross:>7}   marginal {marginal:>7}")


def overturn_report(findings: list) -> None:
    """How often A5's id differs from the one the name search had attached.

    This is the design's whole claim, counted. `agrees` means the gate
    verified a guess; `overturns` means it replaced one, and those rows are
    where the gate changes what the discography contains. Cross-tabulated with
    the adjudication, because an overturn that lands on a WRONG id is the one
    outcome that would argue against the mechanism.
    """
    print()
    print("=" * 74)
    print("DOES A5 VERIFY THE GUESS, OR REPLACE IT?")
    print("=" * 74)
    for source in TARGETS:
        print()
        print(f"  {source}")
        subset = [f for f in findings if f["source"] == source
                  and f["verdict"] in ("proved", "provisional")]
        for kind in ("agrees", "overturns", "fills", "no_verdict"):
            part = [f for f in subset if f["overturn"] == kind]
            if not part:
                continue
            calls = Counter(f["adjudication"] for f in part)
            print(f"    {kind:<11} {len(part):>5} rows   "
                  f"held-id verdict: {dict(calls)}")


def corrected_report(findings: list, cal: dict) -> None:
    """The same rows, with the instrument's measured error taken back out.

    Corrected PER BAND, because the false-wrong rate runs from 19.1% on a
    one-album Discogs row to 0% on a six-album one, and the refused population
    lives in the weak bands. A single flat correction here would understate
    the instrument's contribution by about half.

    Albums are scaled by the mean marginal catalogue of the rows the
    instrument called wrong. That is an ASSUMPTION — a misclassified row
    carries its own catalogue, not the bucket's average — and it is why the
    album figures are given as an estimate while the row counts are not.
    """
    print()
    print("=" * 74)
    print("CORRECTED FOR THE INSTRUMENT — contamination vs catalogue lost")
    print("=" * 74)
    for source in TARGETS:
        leak = leakage_rate(cal[source])
        suffix = (f"   (leakage h={leak:.3f} from the disagree stratum)"
                  if leak is not None else "   (leakage unmeasured)")
        print(f"\n  {source}{suffix}")
        for verdict in ("refused", "provisional", "proved"):
            subset = [f for f in findings
                      if f["source"] == source and f["verdict"] == verdict
                      and f["adjudication"] in ("id_is_right", "id_is_wrong")]
            if not subset:
                continue
            true_wrong = 0.0
            uncorrectable = 0
            for band in BANDS:
                part = [f for f in subset if f["owned_band"] == band]
                if not part:
                    continue
                fwr = false_wrong_rate(cal[source], band)
                observed = sum(1 for f in part
                               if f["adjudication"] == "id_is_wrong")
                if fwr is None or leak is None:
                    uncorrectable += len(part)
                    true_wrong += observed      # uncorrected, and flagged
                    continue
                est = correct_prevalence(observed, len(part),
                                         sensitivity=1.0 - fwr, leakage=leak)
                true_wrong += observed if est is None else est
            n = len(subset)
            observed_wrong = sum(1 for f in subset
                                 if f["adjudication"] == "id_is_wrong")
            wrong_rows = [f for f in subset
                          if f["adjudication"] == "id_is_wrong"]
            mean_marginal = (sum(f["marginal_unowned"] for f in wrong_rows)
                             / len(wrong_rows)) if wrong_rows else 0.0
            total_marginal = sum(f["marginal_unowned"] for f in subset)
            est_bad_albums = true_wrong * mean_marginal
            print(f"    {verdict}  n={n}")
            print(f"      rows wrong   observed {observed_wrong:>5}  "
                  f"({100.0*observed_wrong/n:4.1f}%)   corrected "
                  f"{true_wrong:>7.1f}  ({100.0*true_wrong/n:4.1f}%)"
                  + (f"   [{uncorrectable} uncorrectable]"
                     if uncorrectable else ""))
            print(f"      marginal albums   contamination ~{est_bad_albums:>8.0f}"
                  f"   legitimate ~{total_marginal - est_bad_albums:>8.0f}"
                  f"   of {total_marginal}")


if __name__ == "__main__":
    sys.exit(main())
