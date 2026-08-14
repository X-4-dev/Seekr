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


def classify(row, records) -> dict:
    """One dropped row, bucketed by what its credits actually say."""
    resolved = P._RowAsResolved(row)
    holds = P._verdict_probe._cli._artist_holds_tag_id

    releases = (reference_set_for_albums(records[:8]) or {}).get("releases") or []
    multi = [r for r in releases
             if len((r.get("credited_artist_ids") or ())) >= 2]

    positions, credited_any = [], False
    for release in multi:
        ids = list(release.get("credited_artist_ids") or ())
        for i, tag_id in enumerate(ids):
            if holds(resolved, tag_id):
                credited_any = True
                positions.append(i)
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
        "best_position": min(positions) if positions else None,
        "credit_widths": sorted({len(r.get("credited_artist_ids") or ())
                                 for r in multi}),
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

    Path(args.out).write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in out) + "\n",
        encoding="utf-8")
    print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
