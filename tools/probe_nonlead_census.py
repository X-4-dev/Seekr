"""Option 5's census: WHY are the 3,921 rows dropped before examination?

`_reference_set_for_lead` drops a row when every release its files offer
carries >=2 credited artist ids and the row holds none of the FIRST ones
(C168). That count is a single number and the number does not say which
defect it is. Two very different populations hide inside it:

  * **participant, not lead** -- the row holds one of the credited ids, just
    not the first. The files DO say this row took part; they say someone else
    leads. This is the population a non-lead route would have to serve, and
    the one where the credit itself corroborates the row's own id.

  * **not credited at all** -- the row holds NONE of the credited ids on any
    release it owns. That is not a lead problem. Either the album is bound to
    a row its tags never name, or the row's ids are in a namespace the credit
    does not use. A non-lead route would do nothing for these.

The split decides whether option 5's premise survives: a route is worth
designing only for the first bucket, and only that bucket can use
`_artist_holds_tag_id` positively.

**And WHICH column the credit matches is the second half of the question**
(C169). `_artist_holds_tag_id` answers over all four ids a row carries, so a
bare yes proves only that the files corroborate *some* id this row holds -- and
if that id is the `source_artist_id` anchor, or an `mb_id` stamped `supplied`,
it corroborates the one thing nobody doubted. The residue ruling turns on
whether the credit reaches a GUESS-origin column, so every match is probed per
column, and the guess set comes from `guess_columns`, which delegates to
`artistresolve.is_guess_origin` rather than restating what a guess is.

The per-column probe is the SHIPPED function under a one-field adapter, never a
reimplementation of its comparison, and `classify` asserts on every tag id that
the OR over the four single-column probes equals the whole-row answer. A silent
divergence there would invalidate the added field and nothing else would catch
it.

**The rules are borrowed, never restated** -- `narrow_to_lead`,
`_artist_holds_tag_id` and the reference-set builder all come from the
shipped code via `probe_b2prime_report`, for the reason `matching.py` is this
project's standing example.

Read-only. Writes nothing but its report.
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import probe_b2prime_report as P  # noqa: E402
from tools.probe_verdict_distribution import reference_set_for_albums  # noqa: E402


#: the four id attributes `_artist_holds_tag_id` checks, in its own order.
#: `source_artist_id` is the anchor and is NEVER a guess column -- a credit
#: matching only there has corroborated the binding, not the guess.
_ID_FIELDS = ("source_artist_id", "mb_id", "discogs_id", "deezer_id")


class _OneColumn:
    """`_RowAsResolved` with every id but one blanked out.

    Lets the SHIPPED `_artist_holds_tag_id` answer "does THIS column hold the
    tag id?" without a second copy of its comparison -- the function is an OR
    over the four attributes, so feeding it one attribute at a time decomposes
    it exactly. `classify` asserts that decomposition on every id it probes.
    """

    __slots__ = _ID_FIELDS

    def __init__(self, resolved, keep):
        for field in _ID_FIELDS:
            setattr(self, field,
                    getattr(resolved, field) if field == keep else None)


def classify(row, records) -> dict:
    """One dropped row, bucketed by what its credits actually say."""
    resolved = P._RowAsResolved(row)
    holds = P._verdict_probe._cli._artist_holds_tag_id
    guesses = set(P.guess_columns(row))

    releases = (reference_set_for_albums(records[:8]) or {}).get("releases") or []
    multi = [r for r in releases
             if len((r.get("credited_artist_ids") or ())) >= 2]

    positions, credited_any = [], False
    matched_all, matched_at_best, best = set(), set(), None
    for release in multi:
        ids = list(release.get("credited_artist_ids") or ())
        for i, tag_id in enumerate(ids):
            cols = {f for f in _ID_FIELDS
                    if holds(_OneColumn(resolved, f), tag_id)}
            # The decomposition must be exact, or the column field is fiction.
            assert bool(cols) == bool(holds(resolved, tag_id)), (
                row["id"], tag_id, sorted(cols))
            if cols:
                credited_any = True
                positions.append(i)
                matched_all |= cols
                if best is None or i < best:
                    best, matched_at_best = i, cols
                break

    if credited_any:
        bucket = "participant_nonlead"
    elif multi:
        bucket = "not_credited"
    else:
        # Nothing multi-credit: such a row is not dropped by the lead rule at
        # all, so seeing one here would mean the selection is wrong.
        bucket = "UNEXPECTED_no_multi_credit"

    return {
        "artist_id": row["id"],
        "name": row["name"],
        "bucket": bucket,
        "releases": len(releases),
        "multi_credit_releases": len(multi),
        "best_position": best,
        "credit_widths": sorted({len(r.get("credited_artist_ids") or ())
                                 for r in multi}),
        "guess_columns": sorted(guesses),
        "matched_columns": sorted(matched_all),
        "matched_columns_at_best": sorted(matched_at_best),
        "corroborates_guess": bool(matched_all & guesses),
        "corroborates_guess_at_best": bool(matched_at_best & guesses),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seekr-db", default="sync-diagnostics/seekr-resynced.db")
    ap.add_argument("--beets-db", default=P.DEFAULT_BEETS_DB)
    ap.add_argument("--out", default="sync-diagnostics/nonlead-census.jsonl")
    args = ap.parse_args()

    P._force_utf8_stdout()
    print(f"seekr: {args.seekr_db}\nbeets: {args.beets_db}", flush=True)

    paths = P.owned_paths(args.seekr_db)
    by_dir = P.beets_albums_by_dir(args.beets_db)
    eligible = P.eligible_rows(args.seekr_db)
    print(f"eligible rows: {len(eligible)}", flush=True)

    out, dropped, no_records = [], 0, 0
    for row in eligible:
        records, seen = [], set()
        for key in paths.get(row["id"], ()):
            record = by_dir.get(key)
            if record is not None and record["id"] not in seen:
                seen.add(record["id"])
                records.append(record)
        if len(records) < 1:
            no_records += 1
            continue
        if P.narrow_to_lead(reference_set_for_albums(records[:8]), row) is not None:
            continue
        dropped += 1
        out.append(classify(row, records))

    tally = collections.Counter(e["bucket"] for e in out)
    owned = collections.Counter(
        "1" if e["releases"] == 1 else "2-4" if e["releases"] < 5 else "5+"
        for e in out)
    pos = collections.Counter(e["best_position"] for e in out
                              if e["best_position"] is not None)

    print(f"\nrows with no beets record at all : {no_records}")
    print(f"rows the lead rule DROPPED       : {dropped}\n")
    for bucket, n in tally.most_common():
        print(f"  {bucket:28s} {n:6d}  ({100*n/dropped:.1f}%)")
    print(f"\n  releases held: {dict(owned)}")
    print(f"  best credit position (0 = lead): {dict(sorted(pos.items()))}")

    # C169's open half: does the credit reach a column that was GUESSED?
    part = [e for e in out if e["bucket"] == "participant_nonlead"]
    reach = sum(1 for e in part if e["corroborates_guess"])
    reach_best = sum(1 for e in part if e["corroborates_guess_at_best"])
    anchor_only = [e for e in part if not e["corroborates_guess"]]
    cols = collections.Counter(c for e in part for c in e["matched_columns"])
    guess_hit = collections.Counter(
        c for e in part
        for c in set(e["matched_columns"]) & set(e["guess_columns"]))
    only = collections.Counter(
        ",".join(e["matched_columns"]) for e in anchor_only)

    print()
    print(f"  participants whose credit reaches a GUESS column : "
          f"{reach} / {len(part)}  ({100 * reach / len(part):.1f}%)")
    print(f"    ... at the BEST credit position                 : {reach_best}")
    print(f"    ... reaching only a NON-guess column            : {len(anchor_only)}")
    print(f"  columns the credit matched  : {dict(cols.most_common())}")
    print(f"  of those, guess-origin      : {dict(guess_hit.most_common())}")
    print(f"  non-guess-only, by column set: {dict(only.most_common(6))}")
    print()

    Path(args.out).write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in out) + "\n",
        encoding="utf-8")
    print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
