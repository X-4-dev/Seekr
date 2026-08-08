#!/usr/bin/env python3
"""What does stage 1c actually promote?

C106 measured the route and projected **~1,900 of 5,257 stuck rows
promotable**, on the assumption that stage 1b + stage 1c = two facts = PROVED.

**That assumption was suspended for one day and then restored.** D14 capped
such a verdict at PROVISIONAL because both facts are MusicBrainz editor
assertions; **D15 dropped the cap** once this tool measured what it cost --
8,780 of the 8,822 Discogs provisionals are stage1b-only, so the cap left
99.5% of the population exactly where it was, and the safety it was meant to
buy never appeared (0 disagreements in 25). This tool has therefore been run
in both configurations, and the pair is the measurement.

## What it reports

1. **Verdict movement** -- the number D15 was taken on. Every
   `provisional -> proved` is a row leaving the quarantine that no other
   route could have got it out of, its barcodes being digital UPCs Discogs
   never carried.
2. **Link rate**, against C106's 36.2%, as an instrument check. A wildly
   different figure means this is measuring something else.
3. **Disagreement rate** -- how often stage 1c contradicts the held stage-1b
   id. Under D15 this is no longer the route's purpose, but it is the only
   evidence that has ever spoken to stage 1b's precision on this population,
   and it is what the concession D15 makes should be judged on.

    ./.venv/Scripts/python.exe tools/verify_stage1c.py --n 80

Read-only on both databases. Appends JSONL and resumes -- pass a fresh
`--out` when re-running after a rule change, or it will report the old
configuration's rows as though they were this one's.
"""

from __future__ import annotations

import argparse
import io
import json
import random
import sys
import time
from collections import Counter
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import probe_verdict_distribution as census  # noqa: E402

CENSUS = "import-diagnostics/verdict-census-v2.jsonl"
OUT = "import-diagnostics/stage1c-verification.jsonl"


def stuck_population(path: str) -> list:
    """Discogs provisional, decided by stage 1b alone -- C106's population."""
    out = []
    for line in io.open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if (row.get("discogs") == "provisional"
                and row.get("discogs_stage") == "stage1b"):
            out.append(row)
    return out


def measure(sources, sync, row: dict, albums: list) -> dict:
    rec = census.measure_one(sources, sync, row["artist"], albums)
    rec["census_status"] = row.get("discogs")
    rec["census_stage"] = row.get("discogs_stage")
    rec["census_id"] = row.get("discogs_artist_id")

    # Did the route fire at all? Asked of the shipped helper directly, so a
    # verdict that refuses for an unrelated reason still reports its link.
    rs = census.reference_set_for_albums(albums)
    releases = [r for r in (rs.get("releases") or []) if isinstance(r, dict)]
    try:
        found = sync._stage1c_release_urlrel(sources, releases, "discogs")
    except Exception as exc:
        rec["stage1c_error"] = ("%s: %s" % (type(exc).__name__, exc))[:160]
        found = None
    rec["stage1c_id"] = found[1] if found else None
    rec["has_link"] = found is not None
    if found and row.get("discogs_artist_id"):
        rec["agrees_with_stage1b"] = (
            str(found[1]) == str(row["discogs_artist_id"]))
    return rec


def report(rows: list) -> None:
    print("=" * 70)
    print("STAGE 1C -- what the route promotes, and what that concedes")
    print("=" * 70)
    n = len(rows)
    if not n:
        print("\n  nothing measured yet")
        return
    print("\n  stuck rows sampled: %d" % n)

    print("\n  1. VERDICT MOVEMENT -- the number D15 was taken on")
    moved = Counter()
    for r in rows:
        moved[(r.get("census_status"), r.get("discogs"))] += 1
    promoted = 0
    for (was, now), k in sorted(moved.items(), key=lambda kv: -kv[1]):
        note = ""
        if was == "provisional" and now == "proved":
            promoted = k
            note = "   <- out of quarantine"
        print("     %-12s -> %-12s %3d%s" % (was, now, k, note))
    if rows:
        print("     PROMOTED: %d/%d = %.1f%%"
              % (promoted, len(rows), 100.0 * promoted / len(rows)))

    linked = [r for r in rows if r.get("has_link")]
    print("\n  2. LINK RATE (instrument check against C106's 36.2%%)")
    print("     %d/%d = %.1f%%" % (len(linked), n, 100.0 * len(linked) / n))
    errs = [r for r in rows if r.get("stage1c_error")]
    if errs:
        print("     %d artists errored during the probe" % len(errs))

    judged = [r for r in linked if "agrees_with_stage1b" in r]
    print("\n  3. DISAGREEMENT RATE -- what D15's concession rests on")
    if judged:
        off = [r for r in judged if not r["agrees_with_stage1b"]]
        print("     comparable: %d" % len(judged))
        print("     AGREE:      %d (%.1f%%)"
              % (len(judged) - len(off),
                 100.0 * (len(judged) - len(off)) / len(judged)))
        print("     DISAGREE:   %d (%.1f%%)  <- each is a collision, so the "
              "id is refused rather than proved"
              % (len(off), 100.0 * len(off) / len(judged)))
        for r in off:
            print("        %-38s stage1b=%s  stage1c=%s"
                  % (r["artist"][:38], r["census_id"], r["stage1c_id"]))
    else:
        print("     nothing comparable")



def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    p.add_argument("--census", default=CENSUS)
    p.add_argument("--out", default=OUT)
    p.add_argument("--n", type=int, default=80,
                   help="sample size; 80 matches C106's, so the link rates "
                        "are comparable")
    p.add_argument("--seed", type=int, default=20260808)
    p.add_argument("--report-only", action="store_true")
    args = p.parse_args()
    census._force_utf8_stdout()

    if args.report_only:
        report(census.read_rows(args.out))
        return 0

    census._load_env(_REPO_ROOT / ".env")
    from main import build_sources_from_env  # noqa: E402
    import sync  # noqa: E402

    stuck = stuck_population(args.census)
    print("%d stuck rows (discogs provisional, stage1b-only)\n" % len(stuck))
    random.Random(args.seed).shuffle(stuck)
    by_name = {row["artist"]: row for row in stuck[:args.n * 3]}

    albums = {name: rows
              for name, rows in census.sample_artists(args.beets_db, 0, 0)
              if name in by_name}

    sources = build_sources_from_env({})
    done = census.already_done(args.out)
    ordered = [row["artist"] for row in stuck if row["artist"] in albums]
    todo = [n for n in ordered if n not in done][:args.n]
    print("%d already measured, %d to go\n" % (len(done), len(todo)))

    started = time.time()
    for i, name in enumerate(todo, 1):
        try:
            rec = measure(sources, sync, by_name[name], albums[name])
        except Exception as exc:
            rec = {"artist": name,
                   "fatal": ("%s: %s" % (type(exc).__name__, exc))[:200]}
        census.append_row(args.out, rec)
        if i % 10 == 0 or i == len(todo):
            rate = i / max(time.time() - started, 1e-9)
            print("  [%3d/%d] %5.1f/min  last: %s link=%s"
                  % (i, len(todo), rate * 60, name[:30],
                     rec.get("has_link")))

    print("\n%d artists in %.1f min\n"
          % (len(todo), (time.time() - started) / 60))
    report(census.read_rows(args.out))
    print("\nraw: %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
