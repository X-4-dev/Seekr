#!/usr/bin/env python3
"""How many of B2′'s overturns are real? Adjudicate every one, offline.

`probe_b2prime_report.py` produces a work list: rows where the reference set
built from an artist's own files names a different id than the row holds. It
cannot say whether the overturn is right — that is a separate question and it
needs a separate instrument.

This is that instrument, and it is already built and already calibrated:
`adjudicate_refusals`' **owned-link signal**. It asks one question — does this
row's OWNED catalogue carry the HELD id's album ids? — which is exactly
"is the id the row holds this artist's", so it measures overturn precision
directly and spends no request.

## Why the agreements are adjudicated too

Precision alone is not the claim. C81's claim is an ENRICHMENT: an overturn is
far likelier to sit on a wrong id than an agreement is. Running the same signal
over the columns where the report AGREES gives the base rate that enrichment is
against, from the same instrument on the same population. Without it, a 57%
precision is a number with nothing to be 57% of.

## Deezer and Discogs only

The signal is "do owned albums carry this source's album id". MusicBrainz's
equivalent column is the signal's own control (`owned_mb_linked`), so judging
an `mb_id` overturn with it is circular. `mb_id` overturns stay on the work
list, unscored, and are excluded from every figure here.

## The correction

Raw counts are corrected exactly as `adjudicate_refusals.corrected_report`
does: sensitivity from the false-wrong rates of the owned-count bands actually
observed, and the measured leakage on the `disagree` stratum. Quote no figure
from this tool without those two, as that tool's docstring demands.

## Usage

    ./.venv/Scripts/python.exe -m tools.adjudicate_b2prime \\
        --jsonl import-diagnostics/b2prime-full.jsonl \\
        --cases import-diagnostics/b2prime-adjudication.tsv \\
        --worklist import-diagnostics/b2prime-overturns.tsv \\
        --merged import-diagnostics/b2prime-overturns-adjudicated.tsv

Read-only on both databases and offline. `beets-diagnostics/` is gitignored
production data and must never be force-added.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from tools.adjudicate_refusals import (_force_utf8_stdout, adjudicate,
                                       calibrate, catalogue_facts,
                                       correct_prevalence, false_wrong_rate,
                                       leakage_rate, owned_band)

SOURCE_OF = {"deezer_id": "deezer", "discogs_id": "discogs"}
DEFAULT_SEEKR_DB = "beets-diagnostics/seekr.db"
DEFAULT_URLRELS = "test-environment/e2e-harness/mb_urlrels.json"


def read_rows(path: Path) -> list:
    return [json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def adjudicate_rows(conn, rows) -> tuple:
    """-> (tally, bands, cases), keyed verdict -> source -> call.

    `catalogue_facts` is memoised per (artist, source): an artist can appear
    once per column and the query is the expensive half of the run.
    """
    tally = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    bands = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    cases, facts_cache = [], {}
    for row in rows:
        for entry in row.get("columns") or ():
            source = SOURCE_OF.get(entry["column"])
            if source is None:
                continue
            key = (row["artist_id"], source)
            if key not in facts_cache:
                facts_cache[key] = catalogue_facts(conn, row["artist_id"],
                                                   source)
            facts = facts_cache[key]
            verdict = "agrees" if entry["agrees"] else "OVERTURN"
            call = adjudicate(facts)
            tally[verdict][source][call] += 1
            bands[verdict][source][owned_band(facts.owned_total)] += 1
            if verdict == "OVERTURN":
                cases.append((source, row["artist_id"], row["name"],
                              entry["held"], entry["proved"], call,
                              facts.owned_total, facts.owned_linked))
    return tally, bands, cases


def report(cal, tally, bands) -> None:
    print("ADJUDICATION of B2′'s report, owned-link signal "
          "(offline, calibrated)\n")
    for verdict in ("OVERTURN", "agrees"):
        print(f"  {verdict}")
        for source in ("deezer", "discogs"):
            counts = tally[verdict][source]
            wrong, right = counts["id_is_wrong"], counts["id_is_right"]
            decided = wrong + right
            raw = (100.0 * wrong / decided) if decided else 0.0
            n_band = bands[verdict][source]
            fw = [(false_wrong_rate(cal[source], b), n)
                  for b, n in n_band.items()]
            usable = [(f, n) for f, n in fw if f is not None]
            sens = (1.0 - sum(f * n for f, n in usable)
                    / sum(n for _, n in usable) if usable else None)
            leak = leakage_rate(cal[source])
            true_wrong = (correct_prevalence(wrong, decided, sens, leak)
                          if decided and sens is not None and leak is not None
                          else None)
            corrected = (100.0 * true_wrong / decided
                         if true_wrong is not None and decided else None)
            print(f"    {source:<8} n={sum(n_band.values()):<5} "
                  f"decided={decided:<5} wrong={wrong:<5} right={right:<5} "
                  f"undecidable={counts['undecidable']:<4} "
                  f"RAW {raw:5.1f}%   CORRECTED "
                  f"{('%5.1f%%' % corrected) if corrected is not None else '  n/a'}")
        print()
    print("calibration (quote it with every figure above):")
    for source in ("deezer", "discogs"):
        print(f"  {source:<8} leakage {leakage_rate(cal[source]):.3f}")
    print("\nmb_id overturns are NOT in this table: MusicBrainz is the "
          "signal's own\ncontrol, so adjudicating an mb_id overturn with it "
          "would be circular.")


def write_cases(cases, path: Path) -> None:
    lines = ["# B2′ overturn adjudication — owned-link signal, offline",
             "# id_is_wrong  = the HELD id is not this artist's (overturn "
             "supported)",
             "# id_is_right  = the held id looks right (likely a false "
             "overturn)",
             "# undecidable  = the signal cannot see this row",
             "\t".join(("source", "artist_id", "name", "held", "proved",
                        "call", "owned_total", "owned_linked_to_held"))]
    for case in sorted(cases, key=lambda c: (c[0], c[5], (c[2] or ""))):
        lines.append("\t".join(str(v).replace("\t", " ") for v in case))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_merged(cases, worklist: Path, path: Path) -> int:
    """The operator artifact: the work list with the signal's call beside
    each row, so a reviewer sorts by it instead of joining two files."""
    by_key = {(str(c[1]), c[0]): (c[5], str(c[6]), str(c[7])) for c in cases}
    src = worklist.read_text(encoding="utf-8").splitlines()
    head = [line for line in src if line.startswith("#")]
    body = [line for line in src if not line.startswith("#")]
    columns = body[0].split("\t")
    out = head + [
        "# signal: id_is_wrong = the owned-link signal agrees the held id is "
        "not this artist's",
        "#         id_is_right = the signal defends the held id (likely a "
        "false overturn)",
        "#         n/a = mb_id, not adjudicable by this signal (circular)",
        "\t".join(columns + ["signal", "owned_total", "owned_linked_to_held"])]
    for line in body[1:]:
        fields = line.split("\t")
        record = dict(zip(columns, fields))
        key = (record["artist_id"], SOURCE_OF.get(record["column"], ""))
        out.append("\t".join(fields + list(by_key.get(key, ("n/a", "", "")))))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return len(body) - 1


def main() -> int:
    _force_utf8_stdout()
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--jsonl", default="import-diagnostics/b2prime-full.jsonl",
                   help="probe_b2prime_report.py's raw output")
    p.add_argument("--seekr-db", default=DEFAULT_SEEKR_DB)
    p.add_argument("--urlrels", default=DEFAULT_URLRELS,
                   help="MusicBrainz url-rels, the calibration anchor")
    p.add_argument("--cases", default=None,
                   help="write the per-overturn calls here")
    p.add_argument("--worklist", default=None,
                   help="probe_b2prime_report.py's TSV, to merge into")
    p.add_argument("--merged", default=None,
                   help="write the work list + calls here (needs --worklist)")
    args = p.parse_args()

    if args.merged and not args.worklist:
        p.error("--merged needs --worklist to merge into")

    conn = sqlite3.connect(f"file:{args.seekr_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA cache_size=-200000")
    cal = calibrate(conn, json.loads(
        Path(args.urlrels).read_text(encoding="utf-8")))

    rows = read_rows(Path(args.jsonl))
    tally, bands, cases = adjudicate_rows(conn, rows)
    report(cal, tally, bands)

    if args.cases:
        write_cases(cases, Path(args.cases))
        print(f"\ncases:  {args.cases}  ({len(cases)} adjudicable overturns)")
    if args.merged:
        n = write_merged(cases, Path(args.worklist), Path(args.merged))
        print(f"merged: {args.merged}  ({n} work-list rows)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
