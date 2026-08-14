"""The identity residue, recomputed from two databases rather than quoted.

**This is NOT `export_residue.py`.** That tool saves the operator state a
Phase-B rebuild would destroy (B1/R8: wanted albums, monitor_mode, priority).
This one counts the rows whose identity no file evidence can reach -- the
residue of §0.7, ruled IN by the operator on 2026-08-14 (C172). The word is
overloaded in this project and confusing the two is the mistake most likely to
be made next.

Why it exists: the ruling made the residue a standing statement the project
makes about its own reach, and nothing computed it. The figure lived in spec
prose and in three ad-hoc probes, which is exactly how the P1-P6 ladder numbers
went stale. It also does not hold still -- C167 measured the guess population
as a FLOW, not a stock (2 name-origin anchors minted in 24 adds), so a number
ruled on today is topped up by the next import.

## The four populations

Every rule below is borrowed from shipped code through
`probe_b2prime_report`, never restated -- `matching.py` is this project's
standing example of what a hand-copy costs:

    owns_nothing        >=1 guess-origin id, but no owned album with a path.
                        Nothing to derive a reference set FROM.
    no_beets_record     eligible, but no owned path resolves to a beets album.
    lead_rule_dropped   eligible, has records, and `_reference_set_for_lead`
                        keeps none of them -- the files identify whoever LEADS
                        those releases, which is not this row (C168/C169).
    below_track_floor   eligible, has records, but no release reaches
                        `identityproof.MIN_TRACKS_TO_COMPARE` comparable
                        tracks, so the tracklist arm cannot run.

**The populations overlap, and the tool says so rather than assuming they do
not.** A row can be both dropped by the lead rule and below the floor. The
union is what gets quoted, so it is computed as a union, and a disjoint
partition is reported under an explicit precedence:

    owns_nothing > no_beets_record > lead_rule_dropped > below_track_floor

Never-examined outranks examined-and-undecided because the lead rule drops a
row BEFORE the floor could matter. C168 asserted the four were disjoint by
construction; `--check` tests that claim instead of inheriting it.

## Deriving, never stamping

The decomposition of `lead_rule_dropped` (anchor-copy vs independently
corroborated) is computed at READ time and written nowhere. C171 records why:
stamping those origins would make the guess filter look clean by inventing the
very fact the origin column exists to record, and `artistresolve.GUESS_ORIGINS`
refuses it deliberately. A report may derive what a migration may not write.

    ./.venv/Scripts/python.exe tools/report_residue.py --check

Read-only: both databases are opened `mode=ro&immutable=1`, which is the one
form that touches no -wal/-shm sidecar.
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import probe_b2prime_report as P  # noqa: E402
from tools import probe_nonlead_census as N  # noqa: E402
from tools.probe_verdict_distribution import reference_set_for_albums  # noqa: E402

import identityproof  # noqa: E402

#: What each population was at the ruling, so a run that disagrees is visible
#: rather than quietly authoritative. NOT thresholds -- the library moves and
#: these WILL drift; they are the audit trail.
#:
#: These are C173's figures, which is this tool's own first run. The earlier
#: hand-measured ones are deliberately NOT the baseline: `owns_nothing` 79 and
#: `below_track_floor` 2,245 (C155) were measured on a pre-apply DB over the
#: rows failing C140's old >=2-album eligibility, so they answer a different
#: question and would make `--check` fail forever, which is the same as not
#: checking. Their provenance is in the spec at C155/C168/C172/C173.
RECORDED = {
    "owns_nothing": (34, "C173"),
    "no_beets_record": (36, "C168/C173"),
    "lead_rule_dropped": (3885, "C169/C173"),
    "below_track_floor": (2958, "C173"),
    "TOTAL": (5042, "C173"),
}

PRECEDENCE = ("owns_nothing", "no_beets_record", "lead_rule_dropped",
              "below_track_floor")


def comparable_tracks(record) -> int:
    """Tracks on one beets album that stage 3 could actually compare.

    `albums_by_artist` already applies the filter -- `length > 0` and a
    non-blank title -- when it builds `track_titles`, so counting them here
    reuses that query rather than writing a second one that could disagree
    about what a comparable track is.
    """
    return len(record.get("track_titles") or ())


def populations(seekr_db: str, beets_db: str) -> dict:
    """artist_id sets for the four populations, plus the per-row detail."""
    paths = P.owned_paths(seekr_db)
    by_dir = P.beets_albums_by_dir(beets_db)
    eligible = P.eligible_rows(seekr_db)
    eligible_ids = {r["id"] for r in eligible}

    # owns_nothing: holds a guess but owns nothing with a path, so it never
    # reaches `eligible_rows` at all and needs its own read.
    conn = P._ro(seekr_db)
    try:
        rows = conn.execute(
            "SELECT id, name, source, source_artist_id, "
            + ", ".join(f"{c}, {c}_origin" for c in P.COLUMNS)
            + " FROM artists").fetchall()
    finally:
        conn.close()
    owns_nothing = {r["id"] for r in rows
                    if P.guess_columns(r) and not paths.get(r["id"])}

    sets = {k: set() for k in PRECEDENCE}
    sets["owns_nothing"] = owns_nothing
    detail = {}

    for row in eligible:
        records, seen = [], set()
        for key in paths.get(row["id"], ()):
            record = by_dir.get(key)
            if record is not None and record["id"] not in seen:
                seen.add(record["id"])
                records.append(record)
        if not records:
            sets["no_beets_record"].add(row["id"])
            continue
        if P.narrow_to_lead(reference_set_for_albums(records[:8]), row) is None:
            sets["lead_rule_dropped"].add(row["id"])
            detail[row["id"]] = (row, N.classify(row, records))
        if max(comparable_tracks(r) for r in records) \
                < identityproof.MIN_TRACKS_TO_COMPARE:
            sets["below_track_floor"].add(row["id"])

    return {"sets": sets, "detail": detail, "eligible": eligible_ids,
            "all_rows": {r["id"]: r for r in rows}}


def decompose_dropped(detail, all_rows) -> dict:
    """C171's split of the lead-rule population, derived and never stored.

    A corroboration counts as INDEPENDENT only when the matched column is
    neither `source_artist_id` nor a copy of it: an album is in the library
    BECAUSE the source's artist page listed it, so a tag credit naming that
    same id is the fetch path reflected back.
    """
    out = collections.Counter()
    for aid, (row, entry) in detail.items():
        out[entry["bucket"]] += 1
        anchor = str(all_rows[aid]["source_artist_id"])
        independent = {c for c in entry["matched_columns"]
                       if c != "source_artist_id"
                       and str(all_rows[aid][c]) != anchor}
        if independent & set(entry["guess_columns"]):
            out["independently_corroborated"] += 1
        elif entry["matched_columns"]:
            out["anchor_copy_only"] += 1
        if "deezer_id" in entry["guess_columns"] \
                and "deezer_id" not in entry["matched_columns"]:
            out["deezer_guess_unreachable"] += 1
    return dict(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seekr-db", default="sync-diagnostics/seekr-resynced.db")
    ap.add_argument("--beets-db", default=P.DEFAULT_BEETS_DB)
    ap.add_argument("--out", default="sync-diagnostics/residue-report.json")
    ap.add_argument("--check", action="store_true",
                    help="compare every population against its recorded figure")
    args = ap.parse_args()

    P._force_utf8_stdout()
    print(f"seekr: {args.seekr_db}\nbeets: {args.beets_db}", flush=True)
    print(f"track floor: MIN_TRACKS_TO_COMPARE = "
          f"{identityproof.MIN_TRACKS_TO_COMPARE}\n", flush=True)

    data = populations(args.seekr_db, args.beets_db)
    sets, detail = data["sets"], data["detail"]

    union = set().union(*sets.values())
    partition, claimed = {}, set()
    for name in PRECEDENCE:
        partition[name] = sets[name] - claimed
        claimed |= sets[name]

    print(f"eligible rows (>=1 guess, >=1 owned path): {len(data['eligible'])}")
    print(f"\nRESIDUE: {len(union)} rows\n")
    print(f"  {'population':22s} {'raw':>7s} {'disjoint':>9s}   recorded")
    for name in PRECEDENCE:
        rec, cite = RECORDED[name]
        flag = "" if len(sets[name]) == rec else "   <-- MOVED"
        print(f"  {name:22s} {len(sets[name]):7d} {len(partition[name]):9d}"
              f"   {rec} ({cite}){flag}")
    rec, cite = RECORDED["TOTAL"]
    print(f"  {'TOTAL':22s} {len(union):7d} "
          f"{sum(map(len, partition.values())):9d}   {rec} ({cite})"
          f"{'' if len(union) == rec else '   <-- MOVED'}")

    overlaps = {}
    names = list(PRECEDENCE)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            n = len(sets[a] & sets[b])
            if n:
                overlaps[f"{a} & {b}"] = n
    print(f"\n  overlaps: {overlaps or 'none -- the four are disjoint'}")

    split = decompose_dropped(detail, data["all_rows"])
    print("\n  lead_rule_dropped, decomposed (derived, never stamped):")
    for k, n in sorted(split.items(), key=lambda kv: -kv[1]):
        print(f"    {k:32s} {n}")

    report = {
        "seekr_db": args.seekr_db,
        "beets_db": args.beets_db,
        "min_tracks_to_compare": identityproof.MIN_TRACKS_TO_COMPARE,
        "eligible": len(data["eligible"]),
        "residue_total": len(union),
        "raw": {k: len(v) for k, v in sets.items()},
        "disjoint": {k: len(v) for k, v in partition.items()},
        "precedence": list(PRECEDENCE),
        "overlaps": overlaps,
        "lead_rule_dropped_decomposed": split,
        "recorded": {k: v[0] for k, v in RECORDED.items()},
        "artist_ids": {k: sorted(v) for k, v in partition.items()},
    }
    Path(args.out).write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(f"\nwrote {args.out}")

    if args.check:
        moved = [n for n in PRECEDENCE if len(sets[n]) != RECORDED[n][0]]
        if len(union) != RECORDED["TOTAL"][0]:
            moved.append("TOTAL")
        if moved:
            print(f"\nCHECK FAILED: {', '.join(moved)} differ from the recorded "
                  f"figures. That is a finding, not necessarily a bug -- the "
                  f"library moves and the residue is a flow (C167). Reconcile "
                  f"before quoting either number.")
            return 1
        print("\nCHECK PASSED: every population matches its recorded figure.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
