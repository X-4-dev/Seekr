#!/usr/bin/env python3
"""P0.3, second half -- sweep the track bridge's duration tolerance.

`trackbridge.BRIDGE_DURATION_TOLERANCE_S` ships at **3** and its own docstring
says why that is provisional: every published bridge figure (88.3% reach,
~100% precision over 120 ground-truth tracks -- C29/C30) came from the e2e
probe's DEFAULT of 3. Precision *at* 3 is measured; nothing establishes that 3
is the right point on the reach/precision curve. The spec's P0.3 task carries
the sweep as a second, separate threshold on a separate population, and §12's
C36 records it as not done. This is it.

**This is NOT §5.7's containment tolerance.** That one compares a whole
tracklist against a candidate release (`identityproof`, swept by
`probe_p03_thresholds.py`); this one matches a SINGLE track against a search
hit. Different questions, different populations. Conflating them produced a
contradiction in an earlier draft of the spec, and the two constants must
never be merged.

## The decision rule, fixed in advance by the spec

    keep the tightest tolerance whose precision is >= the +/-3s measurement,
    preferring reach only where precision does not fall.

Registered before the run, so the sweep cannot be read to suit its own result.

## Capture once, sweep offline -- and why that is not just a cost saving

The naive sweep re-runs the probe five times, once per tolerance. That spends
5x the requests, and worse, **it re-searches**: Deezer's search results move
between runs, so two tolerance points would be measured against two different
candidate sets and the difference between them would not be attributable to
the tolerance. A sweep is only a sweep if everything except the swept
parameter is held fixed.

So: one search per track, all hits stored. Then the pick is recomputed offline
at each tolerance. Widening the tolerance only ADDS hits to the eligible set,
and the probe picks `within[0]` -- search order -- so a wider tolerance can
promote an EARLIER hit that was previously excluded. The pick genuinely moves,
which is why the sweep needs all ten hits rather than the one that won at 3.

`/track/{id}` is then fetched only for the distinct picks that actually arise
across the swept points -- usually one per track, at most five.

## It calls the SHIPPED guard

The sweep evaluates `trackbridge.accept_candidate`, the function production
uses, at each parameter point -- the same discipline `probe_p03_thresholds.py`
applies to `tracklists_agree`. A restatement of the rule here would be a
second copy, and the copies on this project drift (see the seekr CLI's
hand-copied matcher).

**One faithfulness note.** `accept_candidate` coerces with `int()`, which
truncates; the real caller feeds it an integer `duration_s` from Spotify or
Last.fm, while our ground truth is beets' float `length`. The sweep therefore
passes `round(length)` -- the integer the shipped path would actually see --
rather than handing a float to a function that would silently truncate it.
Sub-second, but at a tolerance of 1s a truncation is a fifth of the budget.

## The ground truth is the e2e probe's, imported rather than re-queried

`probe_deezer_isrc_bridge.sample_tracks` is the same 120 owned tracks whose
ISRC is known and hidden. Importing it is what makes "over the same ground
truth" a fact about the code rather than a claim in a commit message.

    ./.venv/Scripts/python.exe tools/probe_p03_bridge_tolerance.py
    ./.venv/Scripts/python.exe tools/probe_p03_bridge_tolerance.py --report-only

Read-only on beets.db. Appends and resumes; re-run costs nothing for tracks
already captured.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from collections import Counter
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "test-environment" / "e2e-harness"))

import probe_deezer_isrc_bridge as GT      # noqa: E402  the ground truth
import trackbridge                         # noqa: E402  the SHIPPED guard

#: The points the spec names. 3 is the incumbent and is what the rule compares
#: every other point against.
TOLERANCES = (1, 2, 3, 5, 10)

#: Deezer search hits to consider per track. The e2e probe's `limit=10`; the
#: pick is `within[0]`, so the tail of this list only matters at wide
#: tolerances where an earlier hit becomes eligible.
SEARCH_LIMIT = 10


def capture(sample, out_path, verbose=True):
    """One search per track + `/track/{id}` for every pick the sweep can reach.

    Resumable: a track already in the JSONL is not re-searched, so an
    interrupted run costs only what it had not yet done.
    """
    done = {}
    if os.path.exists(out_path):
        with io.open(out_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                done[row["key"]] = row
        if verbose:
            print(f"resuming: {len(done)} tracks already captured")

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    fh = io.open(out_path, "a", encoding="utf-8", newline="\n")
    try:
        for i, t in enumerate(sample, 1):
            key = f"{t['albumartist']} {t['title']} {t['isrc']}"
            if key in done:
                continue

            q = f'artist:"{t["albumartist"]}" track:"{t["title"]}"'
            d = GT.dz("/search/track", {"q": q, "limit": SEARCH_LIMIT})

            row = {
                "key": key,
                "albumartist": t["albumartist"],
                "title": t["title"],
                "album": t["album"],
                # The integer the shipped caller would supply. See the module
                # docstring: accept_candidate truncates, so rounding here is
                # faithfulness, not tidying.
                "want_s": round(float(t["length"])),
                "isrc": t["isrc"],
                "search_error": d.get("_err") or "",
                "hits": [],
                "track_isrc": {},
            }
            for h in (d.get("data") or []):
                row["hits"].append({
                    "id": h.get("id"),
                    "duration": h.get("duration"),
                    "artist": ((h.get("artist") or {}).get("name") or ""),
                    "title": h.get("title") or "",
                })

            # Fetch /track only for picks the sweep can actually land on.
            for tol in TOLERANCES:
                pick = _pick(row, tol)
                if pick is None:
                    continue
                tid = str(pick["id"])
                if tid in row["track_isrc"]:
                    continue
                full = GT.dz(f"/track/{pick['id']}")
                row["track_isrc"][tid] = (
                    "" if (full or {}).get("_err") else ((full or {}).get("isrc") or ""))

            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            done[key] = row
            if verbose and i % 10 == 0:
                print(f"  {i}/{len(sample)}")
    finally:
        fh.close()
    return [done[k] for k in
            (f"{t['albumartist']} {t['title']} {t['isrc']}" for t in sample)
            if k in done]


def _pick(row, tol):
    """The e2e probe's rule, at an arbitrary tolerance: first hit in SEARCH
    order whose duration the shipped guard accepts.

    Recomputed on read rather than stored. A field derived at capture time
    goes stale silently -- this session has two worked examples of exactly
    that, and both were caught by sampling output rather than reading code.
    """
    for h in row.get("hits") or []:
        if trackbridge.accept_candidate(row["want_s"], h.get("duration"),
                                        tolerance=tol):
            return h
    return None


def sweep(rows):
    """Reach and precision at each tolerance, plus the deltas that matter."""
    n = len(rows)
    table = []
    for tol in TOLERANCES:
        v = Counter()
        artist_fail = []
        for row in rows:
            if row.get("search_error"):
                v["search_failed"] += 1
                continue
            if not row.get("hits"):
                v["no_result"] += 1
                continue
            pick = _pick(row, tol)
            if pick is None:
                v["none_within_tolerance"] += 1
                continue
            v["accepted"] += 1

            if GT.credit_matches(pick["artist"], row["albumartist"]):
                v["artist_ok"] += 1
            else:
                v["artist_wrong"] += 1
                if len(artist_fail) < 6:
                    artist_fail.append(
                        (row["albumartist"], pick["artist"], row["title"]))

            got = (row.get("track_isrc") or {}).get(str(pick["id"]), "")
            if not got:
                v["no_isrc"] += 1
            elif got.upper() in GT.isrc_set(row["isrc"]):
                v["isrc_exact"] += 1
            else:
                v["isrc_differs"] += 1

        acc = v["accepted"]
        table.append({
            "tolerance": tol,
            "n": n,
            "accepted": acc,
            "reach": acc / n if n else 0.0,
            "artist_ok": v["artist_ok"],
            "artist_wrong": v["artist_wrong"],
            "precision": (v["artist_ok"] / acc) if acc else 0.0,
            "isrc_exact": v["isrc_exact"],
            "isrc_exact_rate": (v["isrc_exact"] / acc) if acc else 0.0,
            "no_result": v["no_result"],
            "search_failed": v["search_failed"],
            "none_within_tolerance": v["none_within_tolerance"],
            "artist_fail_examples": artist_fail,
        })
    return table


def report(table):
    print(f"\nP0.3 bridge tolerance sweep -- n={table[0]['n']} ground-truth tracks")
    print("the swept constant is trackbridge.BRIDGE_DURATION_TOLERANCE_S "
          "(ships at 3)\n")
    print(f"  {'tol':>4}  {'reach':>16}  {'ARTIST precision':>20}  "
          f"{'ISRC exact':>16}")
    print("  " + "-" * 62)
    for r in table:
        mark = "  <- ships" if r["tolerance"] == 3 else ""
        print(f"  {r['tolerance']:>3}s  {r['accepted']:>4}/{r['n']:<4}"
              f" = {r['reach']*100:5.1f}%  "
              f"{r['artist_ok']:>4}/{r['accepted']:<4} = {r['precision']*100:5.1f}%  "
              f"{r['isrc_exact']:>4}/{r['accepted']:<4} = "
              f"{r['isrc_exact_rate']*100:5.1f}%{mark}")

    base = next(r for r in table if r["tolerance"] == 3)
    print(f"\n  incumbent (+/-3s): reach {base['reach']*100:.1f}%, "
          f"precision {base['precision']*100:.1f}%")

    # The rule, applied mechanically rather than by eye.
    eligible = [r for r in table if r["precision"] >= base["precision"]]
    tightest = min(eligible, key=lambda r: r["tolerance"]) if eligible else None
    print("\n  DECISION RULE (fixed in advance): keep the tightest tolerance")
    print("  whose precision is >= the +/-3s measurement, preferring reach")
    print("  only where precision does not fall.")
    print(f"\n  points meeting the precision bar: "
          f"{[r['tolerance'] for r in eligible]}")
    if tightest:
        print(f"  tightest of those              : {tightest['tolerance']}s")
        wider = [r for r in table
                 if r["precision"] >= base["precision"]
                 and r["reach"] > tightest["reach"]]
        if wider:
            best = max(wider, key=lambda r: r["reach"])
            print(f"  ...but {best['tolerance']}s holds precision at "
                  f"{best['precision']*100:.1f}% and reaches "
                  f"{best['reach']*100:.1f}% (+{(best['reach']-tightest['reach'])*100:.1f} pts)")
            print("  -> the rule's second clause applies: prefer reach where")
            print("     precision does not fall.")

    for r in table:
        if r["artist_fail_examples"]:
            print(f"\n  artist mismatches at +/-{r['tolerance']}s "
                  f"(the failure that matters):")
            for want, got, title in r["artist_fail_examples"]:
                print(f"    {want[:24]:24} -> {got[:24]:24} | {title[:28]}")


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--n", type=int, default=120,
                   help="ground-truth sample size (default 120, C29/C30's)")
    p.add_argument("--out", default="import-diagnostics/p03-bridge-tolerance.jsonl")
    p.add_argument("--report-only", action="store_true",
                   help="re-sweep the stored capture, spending nothing")
    args = p.parse_args()

    if args.report_only:
        if not os.path.exists(args.out):
            print(f"no capture at {args.out}", file=sys.stderr)
            return 1
        rows = []
        with io.open(args.out, encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    rows.append(json.loads(line))
    else:
        sample = GT.sample_tracks(args.n)
        print(f"{len(sample)} owned tracks sampled (each has a known ISRC)")
        print(f"sweeping tolerances: {', '.join(str(t) for t in TOLERANCES)}s")
        rows = capture(sample, args.out)

    if not rows:
        print("nothing captured", file=sys.stderr)
        return 1
    report(sweep(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
