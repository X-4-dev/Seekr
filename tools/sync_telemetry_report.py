"""
sync_telemetry_report.py — summarise a full sync's telemetry file.

A full sync (sync.sync_all_artists) writes one JSON Lines file per run to
`sync-telemetry/` beside the database — `/data/sync-telemetry/` in the
container, `./data/sync-telemetry/` on the host. This reads one and answers
the questions the 2026-10-02 sync review left open (finding 7):

  * Which source is the run bound by? (per-source request rate, average
    wait per request, 429s, over time)
  * Where does an artist worker's time go? (meta, listings, upserts, track
    fetch, dedupe, durations, art warming, similar artists)
  * Are artist workers parked behind other artists' albums in the shared
    album pool? (queue time per album task, album queue depth over time)
  * Which artists dominate the run?

Standalone: stdlib only, never imports Seekr. Usage:

    python tools/sync_telemetry_report.py ./data/sync-telemetry/sync-20261002T101500Z.jsonl
    python tools/sync_telemetry_report.py ./data/sync-telemetry      # newest file
    python tools/sync_telemetry_report.py FILE --top 30
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

# Phases sync_artist times, in the order they run. "tracks" includes the
# wait for the shared album pool; list_<source> are the concurrent listings
# inside "listings".
PHASES = ("meta", "listings", "upsert", "tracks", "dedupe", "durations",
          "art", "similar")


def _load(path: Path) -> list[dict]:
    if path.is_dir():
        files = sorted(path.glob("sync-*.jsonl"))
        if not files:
            sys.exit(f"no sync-*.jsonl files in {path}")
        path = files[-1]
    print(f"file: {path}")
    records = []
    with path.open(encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                # A run killed mid-write leaves a torn last line.
                print(f"  (skipped unparseable line {n})")
    return records


def _hms(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def _pct(part: float, whole: float) -> str:
    return f"{100 * part / whole:5.1f}%" if whole else "    -"


def _quantile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))]


def _queued(beat: dict):
    """Albums waiting at a heartbeat: the album pool's queue plus every
    duration stage's (None when the file recorded neither)."""
    stages = beat.get("stage_queues")
    if beat.get("album_queue") is None and stages is None:
        return None
    return (beat.get("album_queue") or 0) + sum((stages or {}).values())


def _section(title: str) -> None:
    print()
    print(title)
    print("-" * len(title))


def report(records: list[dict], top: int) -> None:
    start = next((r for r in records if r.get("t") == "start"), {})
    end = next((r for r in records if r.get("t") == "end"), None)
    artists = [r for r in records if r.get("t") == "artist"]
    beats = [r for r in records if r.get("t") == "hb"]
    duration = max((r.get("at", 0) for r in records), default=0)
    workers = start.get("workers") or 0

    _section("Run")
    print(f"started      {start.get('utc', '?')}")
    print(f"duration     {_hms(duration)}"
          + ("" if end else "   (NO end record: the run did not finish)"))
    print(f"artists      {len(artists)} done of {start.get('artists', '?')} "
          f"selected ({start.get('total', '?')} in library)")
    print(f"workers      {workers}")
    print(f"params       {json.dumps(start.get('params', {}))}")
    errors = sum(a.get("errors", 0) for a in artists)
    print(f"albums       {sum(a.get('albums', 0) for a in artists)} listed, "
          f"{sum(a.get('tracks', 0) for a in artists)} tracklists fetched, "
          f"{sum(a.get('deduped', 0) for a in artists)} deduped, "
          f"{sum(a.get('art', 0) for a in artists)} images cached")
    if start.get("params", {}).get("fill_durations"):
        # Since the per-source duration pipeline, its albums are counted in
        # dur_tasks; older files counted them among the album pool's tasks.
        piped = any("dur_tasks" in a for a in artists)
        tasks = sum(a.get("dur_tasks" if piped else "pool_tasks", 0) for a in artists)
        rate = tasks / duration if duration else 0.0
        print(f"durations    {sum(a.get('durations', 0) for a in artists)} track "
              f"durations filled; {sum(a.get('durations_unreachable', 0) for a in artists)} "
              f"album(s) left unstamped for a source outage; "
              f"{tasks} album tasks = {rate:.1f}/s")
    print(f"errors       {errors} across "
          f"{sum(1 for a in artists if a.get('errors'))} artists")
    if not artists:
        return

    # ---- Where artist-worker time went --------------------------------
    _section("Artist-worker time by phase")
    totals = defaultdict(float)
    for a in artists:
        for k, v in a.get("timings", {}).items():
            totals[k] += v
    phase_sum = sum(totals[p] for p in PHASES)
    capacity = workers * duration
    print(f"{'phase':<12}{'total':>12}{'of phases':>11}{'mean/artist':>13}"
          f"{'p95/artist':>12}")
    for p in PHASES:
        per = [a.get("timings", {}).get(p, 0.0) for a in artists]
        print(f"{p:<12}{_hms(totals[p]):>12}{_pct(totals[p], phase_sum):>11}"
              f"{statistics.fmean(per):>12.2f}s{_quantile(per, .95):>11.2f}s")
    print(f"busy: phases add up to {_hms(phase_sum)} of {_hms(capacity)} "
          f"worker capacity ({_pct(phase_sum, capacity).strip()}); the rest is "
          f"workers idle at the start/end of the run.")

    _section("Listings (fetched concurrently per artist)")
    for src in ("discogs", "musicbrainz", "deezer"):
        per = [a["timings"][f"list_{src}"] for a in artists
               if f"list_{src}" in a.get("timings", {})]
        if per:
            print(f"{src:<12} {len(per):>6} artists  mean {statistics.fmean(per):7.2f}s"
                  f"  p95 {_quantile(per, .95):7.2f}s  max {max(per):8.1f}s"
                  f"  total {_hms(sum(per))}")

    # ---- Shared album pool ----------------------------------------------
    _section("Shared album pool (track fetch; and duration fill in files "
             "without a duration pipeline)")
    tasks = sum(a.get("pool_tasks", 0) for a in artists)
    queued = sum(a.get("pool_queued_s", 0.0) for a in artists)
    ran = sum(a.get("pool_run_s", 0.0) for a in artists)
    if tasks:
        print(f"album tasks  {tasks}: queued {_hms(queued)} in total "
              f"(mean {queued / tasks:.2f}s per task), ran {_hms(ran)} "
              f"(mean {ran / tasks:.2f}s per task)")
        waiting = [a for a in artists if a.get("pool_tasks")]
        share = [a["pool_queued_s"] / a["pool_tasks"] for a in waiting]
        print(f"per artist   mean queue per album task: median "
              f"{_quantile(share, .5):.2f}s, p95 {_quantile(share, .95):.2f}s, "
              f"max {max(share):.1f}s")
    else:
        print("no album went through the shared pool")
    depths = [b["album_queue"] for b in beats if b.get("album_queue") is not None]
    if depths:
        print(f"queue depth  min {min(depths)}, median {_quantile(depths, .5)}, "
              f"p95 {_quantile(depths, .95)}, max {max(depths)} "
              f"(sampled every heartbeat)")

    # ---- Duration pipeline ----------------------------------------------
    stage_names = sorted({n for b in beats for n in b.get("stage_queues", {})})
    dur_tasks = sum(a.get("dur_tasks", 0) for a in artists)
    if dur_tasks or stage_names:
        _section("Duration pipeline (one pool per source)")
        if dur_tasks:
            queued = sum(a.get("dur_queued_s", 0.0) for a in artists)
            ran = sum(a.get("dur_run_s", 0.0) for a in artists)
            print(f"albums       {dur_tasks}: queued {_hms(queued)} in total "
                  f"(mean {queued / dur_tasks:.2f}s per album), ran {_hms(ran)} "
                  f"(mean {ran / dur_tasks:.2f}s per album)")
        # The stage whose queue stays up is the source the fill is bound by.
        for n in stage_names:
            per = [b["stage_queues"].get(n, 0) for b in beats if "stage_queues" in b]
            print(f"{n:<12} stage queue median {_quantile(per, .5)}, "
                  f"p95 {_quantile(per, .95)}, max {max(per)}")

    # ---- Pacing over time ---------------------------------------------
    _section("Source pacing over the run (deciles of heartbeats)")
    if beats:
        names = sorted({n for b in beats for n in b.get("sources", {})})
        buckets = [beats[i * len(beats) // 10:(i + 1) * len(beats) // 10]
                   for i in range(10)]
        buckets = [b for b in buckets if b]
        header = f"{'until':>9} {'done':>7} {'queue':>6}  " + "  ".join(
            f"{n[:11]:>24}" for n in names)
        print(header)
        print(f"{'':>9} {'':>7} {'':>6}  " + "  ".join(
            f"{'req/min  wait/req  429':>24}" for _ in names))
        prev_at = 0.0
        for chunk in buckets:
            span = max(chunk[-1]["at"] - prev_at, 1e-9)
            cells = []
            for n in names:
                req = sum(b["sources"].get(n, {}).get("req", 0) for b in chunk)
                wait = sum(b["sources"].get(n, {}).get("wait_s", 0.0) for b in chunk)
                hits = sum(b["sources"].get(n, {}).get("429", 0) for b in chunk)
                cells.append(f"{60 * req / span:7.0f} {wait / req if req else 0:8.2f}s"
                             f" {hits:5d}")
            q = [_queued(b) for b in chunk if _queued(b) is not None]
            print(f"{_hms(chunk[-1]['at']):>9} {chunk[-1].get('done', 0):>7} "
                  f"{max(q) if q else '-':>6}  " + "  ".join(f"{c:>24}" for c in cells))
            prev_at = chunk[-1]["at"]
        print("totals:")
        for n in names:
            req = sum(b["sources"].get(n, {}).get("req", 0) for b in beats)
            wait = sum(b["sources"].get(n, {}).get("wait_s", 0.0) for b in beats)
            hits = sum(b["sources"].get(n, {}).get("429", 0) for b in beats)
            if req:
                print(f"  {n:<13} {req:>8} requests, {60 * req / max(duration, 1e-9):7.1f}/min, "
                      f"avg wait {wait / req:.2f}s, {hits} 429s")
    else:
        print("no heartbeats (the run was shorter than one interval?)")

    # ---- Heaviest artists -----------------------------------------------
    _section(f"Top {top} artists by total phase time")
    def total(a):
        return sum(a.get("timings", {}).get(p, 0.0) for p in PHASES)
    for a in sorted(artists, key=total, reverse=True)[:top]:
        t = a.get("timings", {})
        biggest = sorted(((t.get(p, 0.0), p) for p in PHASES), reverse=True)[:3]
        print(f"{total(a):9.1f}s  {a.get('name', '?')[:40]:<40} "
              f"{a.get('albums', 0):>6} albums  "
              + ", ".join(f"{p} {v:.0f}s" for v, p in biggest if v >= 0.5))

    _section("Reading this")
    print("""\
* The source with a high, rising wait per request is the bottleneck. More
  MAX_WORKERS will not speed it up -- it only queues more threads on it.
* "tracks" is the wall time an artist worker spent with albums in the
  shared pool, including the queue. A high pool queue per task with a deep
  queue means artist workers sat idle behind other artists' albums: the
  case for separating the artist and album pools' sizes.
* "art" large on a first sync (images cached > 0) is serial cover
  downloading inside the artist worker.
* Listings far above their per-source wait x pages point at slow
  responses rather than pacing.""")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("path", type=Path,
                    help="a sync-*.jsonl file, or the directory (newest file)")
    ap.add_argument("--top", type=int, default=15,
                    help="how many of the heaviest artists to list")
    args = ap.parse_args(argv)
    report(_load(args.path), args.top)
    return 0


if __name__ == "__main__":
    sys.exit(main())
