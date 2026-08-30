"""What the rotator did between two state snapshots.

Run on the host against a snapshot directory written by snapshot-state.sh:

    python tools/ip-rotator/diff_snapshots.py
    python tools/ip-rotator/diff_snapshots.py --dir state/snapshots
    python tools/ip-rotator/diff_snapshots.py --from A.json.gz --to B.json.gz

`rotator-state.json` is a cumulative accumulator that has been running across
many sessions, so its own totals answer a different question than "what
happened last week". `success_count` and `fail_count` are monotonic, so the
difference between two snapshots is the exact per-endpoint failure rate over
that window and nothing else.

It is not a pedantic distinction. Over the 2026-08-29 census the cumulative
rate read 88% while the window itself ran at 92.2%, because the accumulator
still carries months of history from earlier broken configurations.

Companion to census.py, which classifies the pool as it stands now. This says
what changed.
"""
from __future__ import annotations

import argparse
import csv as csvmod
import glob
import gzip
import io
import json
import os
import sys

# state.py caps the persisted swap log at this. A snapshot holding exactly this
# many swaps may have silently dropped older ones, which makes any swap count
# derived from it a floor rather than a total.
SWAP_LOG_LIMIT = 200


def load(path: str) -> dict:
    """Read a snapshot, gzipped or not.

    snapshot-state.sh writes .json.gz, but the hand-off artefacts and the
    baseline copies parked beside the live state file are plain .json, and a
    reviewer should not have to care which they were handed.
    """
    if not os.path.exists(path):
        sys.exit(f"no snapshot at {path}")
    opener = gzip.open if path.endswith(".gz") else io.open
    with opener(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def discover(directory: str) -> list[str]:
    """Snapshots in the directory, oldest first.

    The filenames carry a UTC stamp in a sortable format, so lexical order is
    chronological order. Both extensions are accepted for the same reason load()
    accepts both.
    """
    found = glob.glob(os.path.join(directory, "rotator-state-*.json.gz"))
    found += glob.glob(os.path.join(directory, "rotator-state-*.json"))
    return sorted(found)


def endpoint_deltas(a: dict, b: dict) -> list[dict]:
    """Per-endpoint counter movement from `a` to `b`.

    An endpoint absent from `a` is new in the window, so its baseline is zero
    rather than an error -- the pool gained one during the 2026-08-29 census.
    """
    out = []
    for host, rec in sorted(b.get("endpoints", {}).items()):
        old = a.get("endpoints", {}).get(host, {})
        ok = rec.get("success_count", 0) - old.get("success_count", 0)
        bad = rec.get("fail_count", 0) - old.get("fail_count", 0)
        if ok == 0 and bad == 0:
            continue
        out.append({
            "host": host,
            "ok": ok,
            "fail": bad,
            "attempts": ok + bad,
            "rate": ok / (ok + bad) if ok + bad else 0.0,
            "new": host not in a.get("endpoints", {}),
            "last_result": rec.get("last_result"),
            "penalty_level": rec.get("penalty_level", 0),
        })
    return out


def reversed_pair(a: dict, b: dict) -> bool:
    """True if the snapshots were given newest-first.

    The counters only ever increase, so a negative total is proof of order
    rather than a judgement call. Worth catching explicitly: reversed, every
    rate in the report inverts and the output still looks plausible.
    """
    return _total_attempts(b) < _total_attempts(a)


def _total_attempts(state: dict) -> int:
    return sum(r.get("success_count", 0) + r.get("fail_count", 0)
               for r in state.get("endpoints", {}).values())


def swaps_in_window(a: dict, b: dict) -> tuple[list[dict], bool]:
    """The swaps `b` records that `a` did not, and whether that may be a floor.

    Differencing the two lengths is wrong once the log has rolled: it is capped
    at SWAP_LOG_LIMIT, so a busy window can push older entries out and make the
    count read far too low -- or even zero while swaps were happening. Selecting
    by epoch is correct whenever the entries survive at all, and the flag says
    when they might not have.
    """
    seen = {s.get("epoch") for s in a.get("swaps", [])}
    newer = [s for s in b.get("swaps", []) if s.get("epoch") not in seen]
    truncated = len(b.get("swaps", [])) >= SWAP_LOG_LIMIT
    return newer, truncated


def report(a: dict, b: dict, first: str, last: str, top: int) -> int:
    print("ROTATOR SNAPSHOT DIFF")
    print("=" * 78)
    print(f"from  {os.path.basename(first)}")
    print(f"to    {os.path.basename(last)}")
    print()

    if reversed_pair(a, b):
        print("  !! These snapshots are in the wrong order: the counters go")
        print("     backwards. Swap --from and --to; every rate below would")
        print("     otherwise be inverted and still look plausible.")
        return 2

    rows = endpoint_deltas(a, b)
    if not rows:
        print("  No probes at all in this window.")
        print("  Either the manager was stopped, or the two snapshots are the")
        print("  same tick. Check the timestamps in the filenames.")
        return 1

    # Worst first: this report is read to find what is failing, not to admire
    # what works.
    rows.sort(key=lambda r: (-r["fail"], -r["attempts"]))

    print(f"{'endpoint':<34}{'ok':>6}{'fail':>6}{'rate':>7}  {'note':<12}")
    print("-" * 78)
    for r in rows[:top]:
        note = "NEW" if r["new"] else ""
        if r["penalty_level"] >= 2:
            note = (note + " " if note else "") + f"pen{r['penalty_level']}"
        print(f"{r['host']:<34}{r['ok']:>6}{r['fail']:>6}"
              f"{r['rate'] * 100:>6.0f}%  {note:<12}")
    if len(rows) > top:
        print(f"... {len(rows) - top} more, all with fewer failures")

    ok = sum(r["ok"] for r in rows)
    bad = sum(r["fail"] for r in rows)
    print("-" * 78)
    print(f"  endpoints probed in window : {len(rows)}")
    print(f"  probes                     : {ok + bad}")
    print(f"  WINDOW success rate        : {ok / (ok + bad) * 100:.1f}%"
          "   <- quote this, not the cumulative rate")

    newer, truncated = swaps_in_window(a, b)
    print(f"  swaps                      : {len(newer)}")
    for s in newer:
        print(f"      {s.get('at')}  lane {s.get('lane'):>2}  "
              f"{s.get('reason'):<10} {s.get('from')} -> {s.get('to')}")
    if truncated:
        print(f"  !! the later snapshot's swap log is at its {SWAP_LOG_LIMIT}-entry")
        print("     cap, so older swaps may have rolled off: treat the count")
        print("     above as a FLOOR, not a total.")
    return 0


def main(argv=None) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default=os.path.join(here, "state", "snapshots"),
                    help="snapshot directory (default: state/snapshots)")
    ap.add_argument("--from", dest="first", help="explicit earlier snapshot")
    ap.add_argument("--to", dest="last", help="explicit later snapshot")
    ap.add_argument("--top", type=int, default=20,
                    help="how many endpoints to list (default 20)")
    ap.add_argument("--csv", help="also write the per-endpoint rows to this CSV")
    args = ap.parse_args(argv)

    if bool(args.first) != bool(args.last):
        ap.error("--from and --to must be given together")

    if args.first:
        first, last = args.first, args.last
    else:
        found = discover(args.dir)
        if len(found) < 2:
            sys.exit(
                f"need two snapshots in {args.dir}, found {len(found)}. "
                "If it is empty the snapshot cron was never installed -- see "
                "README.md, 'Reviewing a production run'."
            )
        first, last = found[0], found[-1]

    a, b = load(first), load(last)

    # The CSV is written only for a diff the report accepted. It used to be
    # written first, which meant a reversed pair was refused on screen and
    # dumped to disk anyway -- with negative counts whose rate still reads as a
    # perfectly ordinary 91%, because -92/-101 is positive. A refusal that only
    # covers one of two outputs is not a refusal.
    code = report(a, b, first, last, args.top)
    if code == 0 and args.csv:
        rows = endpoint_deltas(a, b)
        with io.open(args.csv, "w", encoding="utf-8", newline="") as fh:
            w = csvmod.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["host"])
            w.writeheader()
            w.writerows(rows)
        print(f"\nwrote {args.csv}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
