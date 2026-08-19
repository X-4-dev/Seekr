#!/usr/bin/env python3
"""Does the SHIPPED 6.1 build reproduce the bound the probe measured?

`probe_truncated_paging.py` measured the rule offline: replay the guard's
tie, page the blinded loser to a raised bound, and apply "decide only if it
still loses". Over the Deezer arm -- 34 ties -- it found **28 decidable
(82.4%)** and 6 where the loser catches up, at a mean 1.8 s a tie.

That measured the RULE. It did not measure the implementation, because the
implementation did not exist yet. This runs the shipped `prove_identity`
over the same 34 artists and checks the two agree.

## Why this is not the same as re-running the probe

The probe replayed one step in isolation, from a guard log line. The shipped
path runs the whole ladder, so an artist can now prove at stage 1 or 1b
before a tie ever forms -- the census measured that kind of run-to-run swing
at 0.06% of paired artists, small but not zero. So the comparison is on the
verdicts whose ORIGIN is `overlap`: those are the ones stage 2b reached, and
they are the only ones this build can claim.

A shortfall against 28 is therefore not automatically a defect; read the
per-artist stage column before concluding anything. A verdict at `overlap`
that the probe called `loser_catches_up` IS a defect, and is reported
separately as a disagreement.

    ./.venv/Scripts/python.exe tools/verify_deep_probe.py

Read-only on the beets DB. Appends JSONL and resumes.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from collections import Counter
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import probe_verdict_distribution as census  # noqa: E402

PAGING = "import-diagnostics/truncated-paging.jsonl"
OUT = "import-diagnostics/deep-probe-verification.jsonl"


def load_ties(path: str, source: str) -> list:
    """The probe's ties for one arm. `--source` is not optional here for the
    same reason it was not optional there: the arms have different yields and
    wildly different costs, and mixing them produced three wrong figures."""
    out = []
    for line in io.open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if row.get("source") == source:
            out.append(row)
    return out


def measure(sources, sync, tie: dict, albums: list, source: str) -> dict:
    rec = census.measure_one(sources, sync, tie["artist"], albums)
    rec["probe_outcome"] = tie.get("outcome")
    rec["probe_winner"] = tie.get("winner")
    rec["probe_blinded"] = tie.get("blinded")
    rec["shipped_stage"] = rec.get("%s_stage" % source)
    rec["shipped_status"] = rec.get(source)
    rec["shipped_id"] = rec.get("%s_artist_id" % source)
    rec["reached_stage2b"] = rec["shipped_stage"] == "overlap"
    rec["agrees"] = (
        rec["reached_stage2b"]
        and str(rec["shipped_id"]) == str(tie.get("winner"))
    )
    return rec


def report(rows: list, source: str) -> None:
    print("=" * 70)
    print("DEEP-PROBE VERIFICATION -- shipped 6.1 against the measured rule")
    print("=" * 70)
    n = len(rows)
    if not n:
        print("\n  nothing measured yet")
        return
    print("\n  ties replayed: %d" % n)
    print("  probe said:    %s"
          % dict(Counter(r.get("probe_outcome") for r in rows)))
    print("  shipped stage: %s"
          % dict(Counter(r.get("shipped_stage") for r in rows)))

    at_2b = [r for r in rows if r.get("reached_stage2b")]
    print("\n  reached a verdict AT stage 2b: %d/%d (%.1f%%)"
          % (len(at_2b), n, 100.0 * len(at_2b) / n))
    recovered = [r for r in rows if r.get("probe_outcome") == "recovered"]
    print("  probe called decidable:        %d/%d (%.1f%%)"
          % (len(recovered), n, 100.0 * len(recovered) / n))

    # The disagreement that would be a defect: the probe said the loser
    # catches up (so the guard was right to abstain) and the shipped build
    # handed the tie to the winner anyway.
    wrong = [r for r in rows
             if r.get("probe_outcome") in ("loser_catches_up",
                                           "still_truncated")
             and r.get("reached_stage2b")]
    print("\n  DISAGREEMENTS (probe said abstain, shipped decided): %d"
          % len(wrong))
    for r in wrong:
        print("    %-38s probe=%s shipped=%s id=%s"
              % (r["artist"][:38], r["probe_outcome"], r["shipped_status"],
                 r["shipped_id"]))

    missed = [r for r in recovered if not r.get("reached_stage2b")]
    if missed:
        print("\n  probe said decidable, shipped did not reach stage 2b: %d"
              % len(missed))
        print("  (read the stage: proving earlier is not a shortfall)")
        for r in missed:
            print("    %-38s stage=%-8s status=%s"
                  % (r["artist"][:38], str(r.get("shipped_stage")),
                     r.get("shipped_status")))

    agree = [r for r in at_2b if r.get("agrees")]
    print("\n  of the %d decided at stage 2b, the winner matches the probe's:"
          " %d" % (len(at_2b), len(agree)))
    off = [r for r in at_2b if not r.get("agrees")]
    for r in off:
        print("    %-38s shipped=%s probe winner=%s"
              % (r["artist"][:38], r["shipped_id"], r["probe_winner"]))


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    p.add_argument("--paging", default=PAGING)
    p.add_argument("--source", default="deezer",
                   help="which arm; the Discogs arm is OFF the add path")
    p.add_argument("--out", default=OUT)
    p.add_argument("--report-only", action="store_true")
    args = p.parse_args()
    census._force_utf8_stdout()

    if args.report_only:
        report(census.read_rows(args.out), args.source)
        return 0

    census._load_env(_REPO_ROOT / ".env")
    from main import build_sources_from_env  # noqa: E402
    import sync  # noqa: E402

    ties = load_ties(args.paging, args.source)
    by_name = {t["artist"]: t for t in ties}
    print("%d %s ties from the paging probe\n" % (len(ties), args.source))

    albums = {name: rows
              for name, rows in census.sample_artists(args.beets_db, 0, 0)
              if name in by_name}
    missing = sorted(set(by_name) - set(albums))
    if missing:
        print("  WARNING: %d not in the beets DB, skipped: %s\n"
              % (len(missing), missing))

    sources = build_sources_from_env({})
    done = census.already_done(args.out)
    todo = [n for n in by_name if n in albums and n not in done]
    print("%d already measured, %d to go\n" % (len(done), len(todo)))

    started = time.time()
    for i, name in enumerate(sorted(todo), 1):
        try:
            rec = measure(sources, sync, by_name[name], albums[name],
                          args.source)
        except Exception as exc:
            rec = {"artist": name,
                   "fatal": ("%s: %s" % (type(exc).__name__, exc))[:200]}
        census.append_row(args.out, rec)
        print("  [%2d/%d] %-36s stage=%s"
              % (i, len(todo), name[:36],
                 rec.get("shipped_stage") or rec.get("fatal")))

    print("\n%d ties in %.1f min\n"
          % (len(todo), (time.time() - started) / 60))
    report(census.read_rows(args.out), args.source)
    print("\nraw: %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
