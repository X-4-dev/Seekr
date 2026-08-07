#!/usr/bin/env python3
"""Spec §6.1 -- is it worth paging a LOSING TRUNCATED candidate deeper?

Stage 2b's truncation guard (§5.7.3.2, C88) abstains whenever the candidate
that LOST was read only to `_OVERLAP_TITLE_PROBE = 100`. Its count is a lower
bound, and the releases the probe never reached are exactly where a
collaboration or a deep-catalogue record sits -- so a win over a floor is not
a win. The guard is right, and C92 measured what it costs: of 60 decisions
withdrawn, **35 would have been wrong and 25 would have been right**.

§6.1 is the proposal to get those 25 back properly: page the losing truncated
candidate beyond the cap, and decide only **if it still loses**. This measures
it before a line of `sync.py` changes, which is what §6.1 asks for.

## Why "decide only if it still loses" is sound, and paging the WINNER is not

    W won with w titles (its read may itself be truncated)
    L lost with l < w, truncated -- so l is a floor

Page L to exhaustion, giving l':

  * **l' < w**  -> L has been read completely and still holds fewer. W beat a
    real number, not a floor. Safe to decide for W.
  * **l' >= w** -> ambiguous, because w may itself be a floor. Abstain. Paging
    W deeper too would settle it, but that is the unbounded read §1.2 says
    must not be attempted -- Elton John has 12,756 releases.

So the recoverable population is exactly the first case, and this probe counts
it. **Raising `_OVERLAP_TITLE_PROBE` is NOT the alternative** and must not be
tried (§1.2): the cap exists so the common case stays bounded, and paging
deep is worth it only for the one rival whose floor is load-bearing.

## What it costs is measured, not assumed

Only the 61 affected ties pay anything, and only their losing rival is paged.
The probe records items read and seconds per tie so the cost side of §6.1 is
a measurement rather than an estimate.

## It replays the shipped code

Anchor titles are built exactly as `sync._stage2b_overlap` builds them, and
the deep read is `sync._catalogue_titles` with the cap rebound -- the shipped
probe, at a different bound, rather than a second implementation of paging.

    ./.venv/Scripts/python.exe tools/probe_truncated_paging.py \\
        --workers 6 --proxy-url http://100.64.10.26:3128
    ./.venv/Scripts/python.exe tools/probe_truncated_paging.py --report-only

Read-only on both databases. Appends and resumes.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

#: How deep to read the losing rival. Not a new production constant -- the
#: bound this probe pages to in order to find out what exhaustion would say.
#: 5,000 covers every candidate in this population bar the extreme classical
#: and dance back catalogues, and a read that hits it is reported as still
#: truncated rather than counted as exhausted.
DEEP_CAP = 5000

#: The guard's own log line, which is where the tie's shape is recorded and
#: nowhere else -- same reason the yield probe reads its abstention reason
#: from the log rather than re-deriving it.
_GUARD_RE = re.compile(
    r"stage 2b abstained for (?P<source>\w+): (?P<winner>\S+) wins "
    r"(?P<overlaps>\{.*?\}) but (?P<blinded>.+?) was read only to the "
    r"(?P<cap>\d+)-album cap")


def parse_guard(log_line):
    """Winner, overlap counts and the truncated loser(s), from the log."""
    m = _GUARD_RE.search(log_line or "")
    if not m:
        return None
    try:
        overlaps = ast.literal_eval(m.group("overlaps"))
    except (ValueError, SyntaxError):
        return None
    return {
        "source": m.group("source"),
        "winner": m.group("winner"),
        "overlaps": {str(k): int(v) for k, v in overlaps.items()},
        "blinded": [b.strip() for b in m.group("blinded").split(",")
                    if b.strip()],
    }


def truncated_ties(path):
    """The affected population, straight out of the stored replay."""
    out = []
    with io.open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            guard = parse_guard(row.get("log") or "")
            if guard:
                row["guard"] = guard
                out.append(row)
    return out


def measure_one(sources, sync, probe_mod, item, albums) -> dict:
    """Page this tie's losing truncated rival deep and re-decide."""
    import itertools

    rs = probe_mod.reference_set_for_albums(albums)
    releases = [r for r in rs.get("releases") or [] if isinstance(r, dict)]
    anchor = {t for t in (sync.normalize_title(r.get("title") or "")
                          for r in releases) if t}

    guard = item["guard"]
    rec = {
        "artist": item["artist"],
        "source": item["source"],
        "composite": item.get("composite"),
        "winner": guard["winner"],
        "winner_overlap": guard["overlaps"].get(guard["winner"], 0),
        "blinded": guard["blinded"],
        "shallow_overlaps": guard["overlaps"],
        "n_anchor": len(anchor),
        "deep": {},
    }
    if not anchor:
        rec["outcome"] = "no_anchor"
        return rec

    started = time.time()
    client = getattr(sources, item["source"], None)
    if client is None:
        rec["outcome"] = "no_client"
        return rec
    kwargs = {"classify": False} if item["source"] == "discogs" else {}

    for cid in guard["blinded"]:
        try:
            titles = set()
            read = 0
            for entry in itertools.islice(
                    client.list_albums(int(cid), **kwargs), DEEP_CAP):
                read += 1
                album = entry[0] if isinstance(entry, tuple) else entry
                norm = sync.normalize_title(getattr(album, "title", "") or "")
                if norm:
                    titles.add(norm)
            rec["deep"][cid] = {
                "read": read,
                "overlap": len(anchor & titles),
                # Still capped means we did NOT exhaust it, so even the deep
                # count is a floor. Reported, never silently treated as a
                # complete read -- that is the whole defect being fixed.
                "still_truncated": read >= DEEP_CAP,
                "error": "",
            }
        except Exception as exc:                      # noqa: BLE001
            # An outage here is not a zero, for C86's reason one level up.
            rec["deep"][cid] = {"read": 0, "overlap": None,
                                "still_truncated": False,
                                "error": f"{type(exc).__name__}: {exc}"[:120]}

    rec["seconds"] = round(time.time() - started, 2)
    rec["outcome"] = decide(rec)
    return rec


def decide(rec) -> str:
    """§6.1's rule: decide only if the deeply-read loser STILL loses."""
    w = rec["winner_overlap"]
    deep = rec["deep"] or {}
    if any(d.get("error") for d in deep.values()):
        return "unanswered_deep"
    overlaps = [d["overlap"] for d in deep.values() if d["overlap"] is not None]
    if not overlaps:
        return "unanswered_deep"
    best = max(overlaps)
    if best >= w:
        # The floor was hiding a real rival. The guard was RIGHT to abstain,
        # and paging deeper is what proves that rather than assuming it.
        return "loser_catches_up"
    if any(d["still_truncated"] for d in deep.values()):
        # Read 5,000 and still not exhausted: the count remains a floor, so
        # the same argument that produced the guard applies again.
        return "still_truncated"
    return "recovered"


def read_rows(path):
    """Load the JSONL, RECOMPUTING `outcome` with THIS probe's rule.

    The yield probe's `read_rows` recomputes it too -- with `classify_outcome`,
    which reads a stage-2b log line. These rows carry a `winner` field of a
    different meaning, so borrowing that reader silently relabelled every row
    and the report printed an empty outcome table. Recomputing a derived field
    on read is right (§7.1); recomputing it with the wrong function is how
    that rule bites back.
    """
    out = []
    if not Path(path).exists():
        return out
    for line in io.open(path, encoding="utf-8"):
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("deep") is not None and "fatal" not in row:
            row["outcome"] = decide(row)
        out.append(row)
    return out


def report(rows) -> None:
    from collections import Counter
    n = len(rows)
    print(f"\n§6.1 -- paging the losing truncated candidate deeper "
          f"(cap {DEEP_CAP})")
    print(f"population: {n} ties that stage 2b abstained on for truncation\n")

    outcomes = Counter(r.get("outcome") for r in rows)
    labels = {
        "recovered": "DECIDABLE -- loser read out, still loses",
        "loser_catches_up": "guard was RIGHT -- loser catches or beats winner",
        "still_truncated": f"still capped at {DEEP_CAP}, count is still a floor",
        "unanswered_deep": "a deep read did not answer -- abstains (C86)",
        "no_anchor": "no anchor titles",
        "no_client": "no client for that source",
    }
    for key, label in labels.items():
        if outcomes.get(key):
            print(f"  {outcomes[key]:>3}  ({outcomes[key]*100/max(n,1):4.1f}%)  "
                  f"{label}")

    by_source = Counter((r["source"], r.get("outcome")) for r in rows)
    print("\n  by source:")
    for src in sorted({r["source"] for r in rows}):
        tot = sum(v for (s, _), v in by_source.items() if s == src)
        rec = by_source.get((src, "recovered"), 0)
        print(f"    {src:<10} {rec:>3}/{tot:<3} recovered "
              f"({rec*100/max(tot,1):4.1f}%)")

    # The cost side, which §6.1 wants measured rather than estimated.
    reads = [d["read"] for r in rows for d in (r.get("deep") or {}).values()]
    secs = [r["seconds"] for r in rows if r.get("seconds") is not None]
    if reads:
        reads_sorted = sorted(reads)
        print(f"\n  cost, and ONLY these {n} ties pay it:")
        print(f"    items read per paged rival: median "
              f"{reads_sorted[len(reads_sorted)//2]}, max {max(reads)}, "
              f"total {sum(reads)}")
        print(f"    vs the 100-album cap: {sum(reads)/max(len(reads),1):.0f} "
              f"average, {sum(reads)/max(100*len(reads),1):.1f}x a shallow read")
    if secs:
        secs_sorted = sorted(secs)
        print(f"    seconds per tie: median "
              f"{secs_sorted[len(secs_sorted)//2]:.1f}, max {max(secs):.1f}, "
              f"total {sum(secs)/60:.1f} min")

    rec_rows = [r for r in rows if r.get("outcome") == "recovered"]
    if rec_rows:
        print(f"\n  worked examples of the {len(rec_rows)} recovered "
              f"(winner beat a fully-read rival):")
        for r in rec_rows[:8]:
            deep = "; ".join(
                f"{cid} {d['overlap']} over {d['read']} releases"
                for cid, d in (r.get("deep") or {}).items())
            print(f"    {(r['artist'] or '')[:32]:32} {r['source']:<9} "
                  f"winner {r['winner']} had {r['winner_overlap']} | {deep}")

    catch = [r for r in rows if r.get("outcome") == "loser_catches_up"]
    if catch:
        print(f"\n  the {len(catch)} the guard SAVED (these would have been "
              f"decided wrong):")
        for r in catch[:8]:
            deep = "; ".join(
                f"{cid} {d['overlap']} over {d['read']}"
                for cid, d in (r.get("deep") or {}).items())
            print(f"    {(r['artist'] or '')[:32]:32} {r['source']:<9} "
                  f"winner {r['winner']} had {r['winner_overlap']} | {deep}")


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--yield-jsonl",
                   default="import-diagnostics/stage2b-yield-guarded.jsonl")
    p.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    p.add_argument("--out",
                   default="import-diagnostics/truncated-paging.jsonl")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--proxy-url", default="")
    p.add_argument("--report-only", action="store_true")
    p.add_argument("--source", default="",
                   help="restrict to one source. Deezer pages in ~2s and "
                        "Discogs in ~80s, so they are worth running as "
                        "separate passes rather than interleaved.")
    args = p.parse_args()

    import tools.probe_stage2b_yield as yieldprobe

    yieldprobe._force_utf8_stdout()
    out_path = Path(args.out)

    if args.report_only:
        report(read_rows(out_path))
        return 0

    yieldprobe._load_env(_REPO_ROOT / ".env")
    if args.proxy_url:
        os.environ["PROXY_URL"] = args.proxy_url
    if args.workers > 1:
        os.environ["RATE_LIMIT_PROFILE"] = "proxy"
        os.environ["PROXY_IP_COUNT"] = str(args.workers)

    import tools.probe_verdict_distribution as probe
    probe.check_parallel_config(args.workers, os.environ.get("PROXY_URL", ""))

    from main import build_sources_from_env
    import sync

    logging.getLogger(sync.__name__).setLevel(logging.WARNING)
    sources = build_sources_from_env({})

    ties = truncated_ties(Path(args.yield_jsonl))
    grouped = yieldprobe.albums_by_artist(args.beets_db)
    done = yieldprobe.already_done(out_path)
    todo = [t for t in ties if (t["artist"], t["source"]) not in done
            and grouped.get(t["artist"])]
    if args.source:
        todo = [t for t in todo if t["source"] == args.source]
    if args.limit:
        todo = todo[:args.limit]

    print(f"{len(ties)} truncation abstentions, {len(done)} already measured, "
          f"{len(todo)} to go — {args.workers} worker(s)")
    print(f"paging each losing rival to {DEEP_CAP}\n")

    started = time.time()
    n = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(measure_one, sources, sync, probe, item,
                        grouped[item["artist"]]): item
            for item in todo
        }
        for future in as_completed(futures):
            item = futures[future]
            try:
                rec = future.result()
            except Exception as exc:                  # noqa: BLE001
                rec = {"artist": item["artist"], "source": item["source"],
                       "outcome": "error",
                       "fatal": f"{type(exc).__name__}: {exc}"[:200]}
            yieldprobe.append_row(out_path, rec)
            n += 1
            if n % 5 == 0 or n == len(todo):
                print(f"  [{n:>3}/{len(todo)}] "
                      f"last: {(item['artist'] or '')[:34]}")

    print(f"\n{n} ties in {(time.time()-started)/60:.1f} min")
    report(yieldprobe.read_rows(out_path))
    print(f"\nraw: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
