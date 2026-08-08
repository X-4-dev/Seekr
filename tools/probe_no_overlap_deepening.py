#!/usr/bin/env python3
"""C112: when NOBODY wins, is the zero a measurement or a floor?

6.1 pages the truncated LOSER deeper, on the argument that a truncated
WINNER needs nothing -- reading further can only raise a count that already
won. Sound, and it does not cover the case where **every** rival's window
reads zero. Nothing has won, `choose_by_overlap` returns `no_overlap`, and
the deepening branch is never entered. **A floor of zero is not a
measurement of zero.**

The case is real: `Gustav Holst; Berlin Philharmonic Orchestra` reads 0/0
shallow and 1/0 deep, so it is decidable and the shipped build refuses it.

## What this measures, and what it deliberately does not

`no_overlap` is **184 of the 477 Deezer ties (38.6%)** -- 5.4x the population
6.1 addressed, so this is not a rounding error and it is also not free. Three
questions, in the order that decides whether to build anything:

1. **How many of the 184 even have a truncated rival?** A tie where every
   rival exhausted inside 100 items has real zeros, and no bound helps it.
   This is the only population that can move.
2. **Of those, how many DECIDE** once every rival is read to 500 and 6.1's own
   rule is applied -- a strict win, with any rival still truncated below the
   leader keeping the abstention.
3. **What does it cost**, per tie and in total, against 6.1's measured 1.8 s.

**Deezer only.** The Discogs arm is off the add path by C107's cost finding
and nothing here reopens that.

**The tie population is v1's 670**, the same set `probe_stage2b_yield.py` and
`probe_truncated_paging.py` used, so this figure is comparable with C107's 34.
It is NOT the v2 census's tie population, which is a different set.

## It does not decide anything

This sizes the population and the cost. Whether to deepen every rival on a
`no_overlap` refusal is a build decision, and 6.1's own bound was derived by
measuring first. This is that measurement, not that build.

    ./.venv/Scripts/python.exe tools/probe_no_overlap_deepening.py

Read-only on both databases. Appends JSONL and resumes.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import probe_verdict_distribution as census  # noqa: E402

YIELD = "import-diagnostics/stage2b-yield-guarded.jsonl"
OUT = "import-diagnostics/no-overlap-deepening.jsonl"

#: The bound 6.1 ships at. Deliberately the SAME one: the question is whether
#: the existing bound reaches a population it currently skips, not whether a
#: different bound would be better.
DEEP_CAP = 500

_REFUSED_RE = re.compile(r"stage 2b refused for \w+: (?P<reason>\w+)")


def no_overlap_ties(path: str, source: str) -> list:
    """The ties that refused because EVERY rival scored zero.

    Read from the guarded yield run's own log line rather than re-derived:
    the reason is recorded there and nowhere else, which is the same choice
    `probe_truncated_paging.py` made for the guard's abstention.
    """
    out = []
    for line in io.open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if row.get("source") != source:
            continue
        m = _REFUSED_RE.search(row.get("log") or "")
        if m and m.group("reason") == "no_overlap":
            out.append(row)
    return out


def measure(sources, sync, tie: dict, albums: list) -> dict:
    """Shallow-read every rival; deep-read them only if one was truncated."""
    rs = census.reference_set_for_albums(albums)
    anchor = {t for t in (sync.normalize_title(r.get("title") or "")
                          for r in (rs.get("releases") or [])) if t}
    rec = {
        "artist": tie["artist"],
        "source": tie["source"],
        "rivals": tie.get("rivals") or [],
        "n_anchor": len(anchor),
        "shallow": {},
        "deep": {},
    }
    if not anchor:
        rec["outcome"] = "no_anchor"
        return rec

    started = time.time()
    for cid in rec["rivals"]:
        probe = sync._catalogue_titles(sources, tie["source"], cid)
        if probe is None:
            rec["shallow"][str(cid)] = {"overlap": None, "truncated": None}
            continue
        rec["shallow"][str(cid)] = {
            "overlap": len(anchor & probe.titles),
            "truncated": probe.truncated,
        }
    rec["shallow_seconds"] = round(time.time() - started, 2)

    if any(v["overlap"] is None for v in rec["shallow"].values()):
        rec["outcome"] = "unanswered_shallow"
        return rec
    if any(v["overlap"] for v in rec["shallow"].values()):
        # The shallow read no longer says zero for everyone. Deezer's ordering
        # is not stable across days (C112), so this is expected on some rows
        # and it means the tie is not in the population being sized.
        rec["outcome"] = "not_no_overlap_now"
        return rec
    if not any(v["truncated"] for v in rec["shallow"].values()):
        # Every rival exhausted inside the cap, so the zeros are measurements.
        # No bound reaches this tie and it is the honest kind of refusal.
        rec["outcome"] = "real_zeros"
        return rec

    started = time.time()
    for cid in rec["rivals"]:
        probe = sync._catalogue_titles(sources, tie["source"], cid,
                                       cap=DEEP_CAP)
        if probe is None:
            rec["deep"][str(cid)] = {"overlap": None, "truncated": None}
            continue
        rec["deep"][str(cid)] = {
            "overlap": len(anchor & probe.titles),
            "truncated": probe.truncated,
        }
    rec["deep_seconds"] = round(time.time() - started, 2)
    rec["outcome"] = decide(rec)
    return rec


def decide(rec) -> str:
    """6.1's rule, applied to every rival instead of only the loser."""
    deep = rec["deep"]
    if any(v["overlap"] is None for v in deep.values()):
        return "unanswered_deep"
    overlaps = {cid: v["overlap"] for cid, v in deep.items()}
    best = max(overlaps.values())
    if best == 0:
        return "still_zero"
    leaders = [cid for cid, n in overlaps.items() if n == best]
    if len(leaders) > 1:
        # Equal overlap is the refusal stage 3 exists to break, not a loss.
        return "equal_overlap"
    # A rival still truncated BELOW the leader keeps its abstention: its count
    # is a floor, which is the argument that produced the guard in the first
    # place, one bound up.
    if any(v["truncated"] and v["overlap"] < best
           for cid, v in deep.items() if cid not in leaders):
        return "still_truncated"
    return "decidable"


def report(rows: list) -> None:
    print("=" * 70)
    print("C112 -- can deepening reach the no_overlap refusals?")
    print("=" * 70)
    n = len(rows)
    if not n:
        print("\n  nothing measured yet")
        return
    outcomes = Counter(r.get("outcome") for r in rows)
    print("\n  no_overlap ties measured: %d" % n)
    for key, label in (
        ("real_zeros", "every rival exhausted -- no bound reaches these"),
        ("not_no_overlap_now", "shallow no longer reads zero (ordering drift)"),
        ("unanswered_shallow", "a rival did not answer"),
        ("decidable", "DECIDABLE once every rival is read to %d" % DEEP_CAP),
        ("equal_overlap", "equal overlap -- stage 3's population"),
        ("still_zero", "still zero at the deep bound"),
        ("still_truncated", "a rival still truncated below the leader"),
        ("unanswered_deep", "a deep read did not answer"),
        ("no_anchor", "no anchor titles"),
    ):
        if outcomes.get(key):
            print("    %-4d  %-6.1f%%  %s"
                  % (outcomes[key], 100.0 * outcomes[key] / n, label))

    movable = [r for r in rows if r.get("deep")]
    print("\n  ties with at least one truncated rival (the only ones that "
          "can move): %d/%d (%.1f%%)"
          % (len(movable), n, 100.0 * len(movable) / n))
    if movable:
        dec = [r for r in movable if r["outcome"] == "decidable"]
        print("  of those, DECIDABLE: %d (%.1f%% of the movable, %.1f%% of "
              "all %d)"
              % (len(dec), 100.0 * len(dec) / len(movable),
                 100.0 * len(dec) / n, n))
        secs = [r["deep_seconds"] for r in movable if "deep_seconds" in r]
        if secs:
            print("\n  cost of the deep pass, per tie: mean %.1fs, worst "
                  "%.1fs, total %.1f min"
                  % (sum(secs) / len(secs), max(secs), sum(secs) / 60.0))
            print("  (6.1's own deep pass measured a mean 1.8s a tie, but it "
                  "reads ONE rival; this reads every one)")
    shallow = [r["shallow_seconds"] for r in rows if "shallow_seconds" in r]
    if shallow:
        print("\n  shallow pass: total %.1f min over %d ties"
              % (sum(shallow) / 60.0, len(shallow)))


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    p.add_argument("--yield-file", default=YIELD)
    p.add_argument("--source", default="deezer",
                   help="Discogs is off the add path; nothing here reopens it")
    p.add_argument("--out", default=OUT)
    p.add_argument("--limit", type=int, default=0, help="0 = all")
    p.add_argument("--report-only", action="store_true")
    args = p.parse_args()
    census._force_utf8_stdout()

    if args.report_only:
        report(census.read_rows(args.out))
        return 0

    census._load_env(_REPO_ROOT / ".env")
    from main import build_sources_from_env  # noqa: E402
    import sync  # noqa: E402

    ties = no_overlap_ties(args.yield_file, args.source)
    by_name = {t["artist"]: t for t in ties}
    print("%d %s no_overlap ties\n" % (len(ties), args.source))

    albums = {name: rows
              for name, rows in census.sample_artists(args.beets_db, 0, 0)
              if name in by_name}
    missing = sorted(set(by_name) - set(albums))
    if missing:
        print("  WARNING: %d not in the beets DB, skipped\n" % len(missing))

    sources = build_sources_from_env({})
    done = census.already_done(args.out)
    todo = sorted(n for n in by_name if n in albums and n not in done)
    if args.limit:
        todo = todo[:args.limit]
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
            print("  [%3d/%d] %5.1f/min, ~%.0f min left   last: %s -> %s"
                  % (i, len(todo), rate * 60,
                     (len(todo) - i) / rate / 60 if rate else 0,
                     name[:30], rec.get("outcome") or rec.get("fatal")))

    print("\n%d ties in %.1f min\n"
          % (len(todo), (time.time() - started) / 60))
    report(census.read_rows(args.out))
    print("\nraw: %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
