#!/usr/bin/env python3
"""Does removing a nonexistent rival actually DECIDE the tie?

`DiscogsClient.list_albums` used to raise on a 404, so a stage 2b rival that
provably is not an artist arrived as an outage and blocked the decision. The
census sized that population exactly -- **19 of 169 Discogs `tie` refusals
(11.2%)**, listed in `import-diagnostics/discogs-tie-dead-rivals.json` -- and
the hand-off was explicit that 11.2% is **the size of the blocked population,
not a promotion rate**. Nothing had measured what those 19 do once unblocked.

This measures it, by replaying the SHIPPED ladder over exactly those 19 rows.

## What "decided" is not

Dropping a dead rival leaves a tie of one candidate on 18 of the 19. That is
NOT automatically a verdict: `choose_by_overlap` still needs the survivor's
catalogue to hold one of our releases. A survivor with zero overlap loses to
nobody and the tie stands -- 0 v 0 is still a tie. So the three outcomes here
are `promoted` (a verdict where the census refused), `still_refused` (with its
new reason, which is the interesting one), and `error`.

## The precision question, and its limit

Where a verdict appears, the winner is reported against the row's `live`
rivals from the census artifact. That checks the winner is the id that still
exists -- it does NOT establish the id is the right artist. Only the owned-link
adjudication in `probe_stage2b_yield.py` reaches that, and it cannot judge an
id whose catalogue was never fetched. **Read a promotion here as "the ladder
now reaches a decision", not as "the decision is correct."**

## Running it

Single worker, direct. 19 artists is a couple of hundred requests, which one
lane clears in a few minutes, so this stays single-worker for simplicity.

**Correction 2026-08-27:** this docstring used to justify the single lane by
claiming Discogs' rate limit is per TOKEN rather than per exit IP. **That is
wrong** -- the bucket is the source IP alone, and the rotator DOES scale
Discogs linearly (`tools/probe_discogs_ratelimit_key.py`). If you ever want
this probe faster, adding lanes is a legitimate route; it was never the reason
to keep it at one.

    ./.venv/Scripts/python.exe tools/probe_dead_rival_yield.py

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

DEAD_RIVALS = "import-diagnostics/discogs-tie-dead-rivals.json"
OUT = "import-diagnostics/dead-rival-yield.jsonl"


def load_targets(path: str) -> list:
    """The 19 rows, as the census recorded them.

    Keyed on `artist` because that is what `sample_artists` groups by and what
    `already_done` resumes on -- the same key the census used, so a row here
    and a row there are the same artist by construction rather than by a join
    nobody validated.
    """
    doc = json.load(io.open(path, encoding="utf-8"))
    return list(doc.get("rows") or [])


def measure(sources, sync, row: dict, albums: list) -> dict:
    """Replay the ladder for one artist and score it against the census."""
    rec = census.measure_one(sources, sync, row["artist"], albums)
    rec["census_rivals"] = row.get("rivals") or []
    rec["census_nonexistent"] = row.get("nonexistent") or []
    rec["census_live"] = row.get("live") or []
    verdict = rec.get("discogs")
    if verdict in (None, "error"):
        rec["outcome"] = "error"
    elif verdict == "refused":
        rec["outcome"] = "still_refused"
    else:
        rec["outcome"] = "promoted"
        rec["winner_is_live_rival"] = (
            str(rec.get("discogs_artist_id"))
            in {str(x) for x in rec["census_live"]}
        )
    return rec


def report(rows: list) -> None:
    print("=" * 68)
    print("DEAD-RIVAL YIELD -- what the 19 blocked ties do once unblocked")
    print("=" * 68)
    outcomes = Counter(r.get("outcome") for r in rows)
    n = len(rows)
    if not n:
        print("\n  nothing measured yet")
        return
    print("\n  measured: %d" % n)
    for key in ("promoted", "still_refused", "error"):
        if outcomes.get(key):
            print("    %-16s %3d  (%5.1f%% of %d)"
                  % (key, outcomes[key], 100.0 * outcomes[key] / n, n))

    promoted = [r for r in rows if r.get("outcome") == "promoted"]
    if promoted:
        # The attribution, and it is not the same number as `promoted`. Only
        # a verdict whose ORIGIN is `overlap` was reached by stage 2b, which
        # is the only thing this fix changed. A row that proves at stage 1 or
        # 1b this run and refused during the census moved for an unrelated
        # reason -- the census's own regression check measured six of seven
        # such swings recovering when re-run -- and crediting it here would
        # inflate the yield with run-to-run variance.
        at_2b = [r for r in promoted if r.get("discogs_stage") == "overlap"]
        elsewhere = [r for r in promoted
                     if r.get("discogs_stage") != "overlap"]
        print("\n  promoted AT STAGE 2B (origin=overlap) -- the fix's own "
              "yield: %d/%d  (%.1f%%)"
              % (len(at_2b), n, 100.0 * len(at_2b) / n))
        if elsewhere:
            print("  promoted at another stage -- NOT attributable to this "
                  "fix, read as run variance: %d" % len(elsewhere))
            for r in sorted(elsewhere, key=lambda r: r["artist"]):
                print("    %-34s stage=%s" % (r["artist"][:34],
                                              r.get("discogs_stage")))
        print("\n  promoted, by verdict and stage:")
        for r in sorted(promoted, key=lambda r: r["artist"]):
            live = "live" if r.get("winner_is_live_rival") else "NOT-live"
            print("    %-34s %-12s %-10s id=%s (%s), corrob=%s"
                  % (r["artist"][:34], r["discogs"],
                     str(r.get("discogs_stage")), r.get("discogs_artist_id"),
                     live, r.get("discogs_corroboration")))
        off = [r for r in promoted if not r.get("winner_is_live_rival")]
        print("\n  winner is one of the census's LIVE rivals: %d/%d"
              % (len(promoted) - len(off), len(promoted)))
        if off:
            print("  NOT a census rival (the ladder took a different route "
                  "this run) -- inspect before quoting:")
            for r in off:
                print("    %s: won %s, census rivals %s"
                      % (r["artist"], r.get("discogs_artist_id"),
                         r["census_rivals"]))

    still = [r for r in rows if r.get("outcome") == "still_refused"]
    if still:
        print("\n  still refused, by reason:")
        for reason, k in Counter(
                r.get("discogs_refusal") for r in still).most_common():
            print("    %-14s %3d" % (str(reason), k))
        print("\n  the rows the fix did not reach:")
        for r in sorted(still, key=lambda r: r["artist"]):
            print("    %-34s %-12s rivals now=%s (census %s, dead %s)"
                  % (r["artist"][:34], str(r.get("discogs_refusal")),
                     r.get("discogs_rivals"), r["census_rivals"],
                     r["census_nonexistent"]))

    errs = [r for r in rows if r.get("outcome") == "error"]
    if errs:
        print("\n  errors -- NOT refusals, exclude from any denominator:")
        for r in errs:
            print("    %s: %s" % (r["artist"], r.get("discogs_error")))

    print("\n  Deezer, for contrast (it never had this defect):")
    for status, k in Counter(r.get("deezer") for r in rows).most_common():
        print("    %-14s %3d" % (str(status), k))


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    p.add_argument("--dead-rivals", default=DEAD_RIVALS)
    p.add_argument("--out", default=OUT)
    p.add_argument("--report-only", action="store_true",
                   help="re-read --out and print the report; calls nothing")
    args = p.parse_args()
    census._force_utf8_stdout()

    if args.report_only:
        report(census.read_rows(args.out))
        return 0

    census._load_env(_REPO_ROOT / ".env")
    from main import build_sources_from_env  # noqa: E402
    import sync  # noqa: E402

    targets = load_targets(args.dead_rivals)
    by_name = {row["artist"]: row for row in targets}
    print("%d ties with a nonexistent rival\n" % len(targets))

    # One pass over the beets DB, as the census does, then filtered -- the
    # grouping is the same code, so a row here IS the census's row.
    albums = {name: rows
              for name, rows in census.sample_artists(args.beets_db, 0, 0)
              if name in by_name}
    missing = sorted(set(by_name) - set(albums))
    if missing:
        print("  WARNING: %d not found in the beets DB, skipped: %s\n"
              % (len(missing), missing))

    sources = build_sources_from_env({})
    done = census.already_done(args.out)
    todo = [n for n in by_name if n in albums and n not in done]
    print("%d already measured, %d to go\n" % (len(done), len(todo)))

    started = time.time()
    for i, name in enumerate(sorted(todo), 1):
        try:
            rec = measure(sources, sync, by_name[name], albums[name])
        except Exception as exc:
            rec = {"artist": name,
                   "fatal": ("%s: %s" % (type(exc).__name__, exc))[:200]}
        census.append_row(args.out, rec)
        print("  [%2d/%d] %-36s %s"
              % (i, len(todo), name[:36],
                 rec.get("outcome") or rec.get("fatal")))

    print("\n%d artists in %.1f min\n" % (len(todo), (time.time() - started) / 60))
    report(census.read_rows(args.out))
    print("\nraw: %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
