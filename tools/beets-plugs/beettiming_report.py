"""Summarise a beettiming.jsonl: where did a `beet import` spend its time?

    python beettiming_report.py beettiming.jsonl [more.jsonl ...] [--run ID] [--top N]

Standard library only, so it runs anywhere the file can be copied to. See
beettiming.py for what each record kind means.

Read the sections in this order:

1. Pipeline stages. With `threaded: yes`, each importer stage has its own thread
   and they overlap. The stage whose busy time is nearest 100% of wall time is
   the bottleneck. Speeding up any other stage buys nothing.
2. Whatever the bottleneck stage is waiting on. For `lookup`, that's the
   metadata sources (which run concurrently, so look at "slowest source") and
   their HTTP hosts. For `files`, it's move vs write vs listeners. For a plugin
   stage, it's that plugin's HTTP.
3. `choose` in an interactive run includes time you spent at the prompt. That
   is not beets being slow.
"""

import argparse
import json
import sys
from collections import defaultdict

# Importer stages that share one pipeline thread (see beets/importer/stages.py:
# choose_match, the duplicate check and the library add all run in user_query).
_PIPELINE_STAGE = {
    "lookup": "lookup",
    "choose": "user_query",
    "duplicate_check": "user_query",
    "library_add": "user_query",
    "files": "manipulate_files",
    "finalize": "manipulate_files",
}


# Metadata-source methods beettiming wraps. They call each other: beets'
# SearchApiMetadataSourcePlugin.candidates -> albums_for_ids -> album_for_id per
# result, so a nested span's time is already inside its parent's.
_SOURCE_METHODS = frozenset((
    "candidates", "item_candidates", "album_for_id", "track_for_id",
    "albums_for_ids", "tracks_for_ids",
))


def source_times(spans):
    """Per-method source rows, and per album each source's OUTERMOST time.

    Returns ({row label: [ms, ...]}, {task: {plugin: ms}}). Nested calls get their
    own rows, labelled with the method they ran inside, but only outermost calls
    count towards an album's per-source time. Summing every level would count the
    same seconds two or three times.
    """
    rows = defaultdict(list)
    per_lookup = defaultdict(dict)
    for s in spans:
        if s["kind"] != "source":
            continue
        nested = s.get("parent") in _SOURCE_METHODS
        label = f"{s.get('plugin')}.{s['name']}"
        if nested:
            label += f" (inside {s['parent']})"
        rows[label].append(s["ms"])
        if not nested and "task" in s:
            plugin = s.get("plugin")
            per_lookup[s["task"]][plugin] = per_lookup[s["task"]].get(plugin, 0.0) + s["ms"]
    return rows, per_lookup


_IMAGE_METHODS = frozenset((
    "resize", "deinterlace", "get_size", "get_format", "reformat", "compare",
    "write_metadata",
))


def ratelimit_summary(spans):
    """[(host, text)]: per host, the lowest 'remaining' budget any response
    reported and how many responses asked the client to back off."""
    per_host = defaultdict(lambda: {"remaining": defaultdict(list), "retry_after": 0,
                                    "responses": 0})
    for s in spans:
        if s["kind"] != "http" or not s.get("rl"):
            continue
        entry = per_host[s["name"]]
        entry["responses"] += 1
        for header, value in s["rl"].items():
            if header == "retry-after":
                entry["retry_after"] += 1
            elif header.endswith("remaining"):
                try:
                    entry["remaining"][header].append(float(value))
                except (TypeError, ValueError):
                    pass
    out = []
    for host, entry in sorted(per_host.items()):
        parts = [f"{entry['responses']} responses"]
        for header, values in sorted(entry["remaining"].items()):
            parts.append(f"{header} min {min(values):g}, "
                         f"at 0 on {sum(1 for v in values if v <= 0)}")
        if entry["retry_after"]:
            parts.append(f"Retry-After on {entry['retry_after']}")
        out.append((host, "; ".join(parts)))
    return out


def load(paths, run=None):
    meta, spans = {}, []
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue  # a line cut off by a kill mid-write
                if run and rec.get("run") != run:
                    continue
                if rec.get("kind") == "meta":
                    meta[rec["run"]] = rec
                else:
                    spans.append(rec)
    return meta, spans


def pct(values, q):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))]


def fmt_s(ms):
    s = ms / 1000.0
    if s >= 3600:
        return f"{s / 3600:.2f}h"
    if s >= 60:
        return f"{s / 60:.1f}m"
    return f"{s:.1f}s"


def busy_ms(spans):
    """How long at least one of `spans` was running: the union of their
    [t, t + ms] intervals. Equal to their sum while they never overlap (one
    pipeline thread per stage); less once a stage works on several albums at
    once, where the sum would put it over 100% of wall time."""
    total = 0.0
    end = None
    for start, stop in sorted((s["t"] * 1000.0, s["t"] * 1000.0 + s["ms"]) for s in spans):
        if end is None or start >= end:
            total += stop - start
            end = stop
        elif stop > end:
            total += stop - end
            end = stop
    return total


def stats_row(label, values, wall_ms=None, busy=None):
    """`busy`: the stage's busy time for %wall, when it isn't sum(values)."""
    total = sum(values)
    share = f"{100.0 * (total if busy is None else busy) / wall_ms:6.1f}%" if wall_ms else ""
    return (f"  {label:<44} {len(values):>7} {fmt_s(total):>9} {share:>7} "
            f"{pct(values, .5) / 1000:>7.2f}s {pct(values, .9) / 1000:>7.2f}s "
            f"{max(values) / 1000 if values else 0:>8.2f}s")


HEADER = (f"  {'':<44} {'count':>7} {'total':>9} {'%wall':>7} "
          f"{'p50':>8} {'p90':>8} {'max':>9}")


def run_report(run_id, meta, spans, top):
    out = []
    session = [s for s in spans if s["kind"] == "session"]
    t_start = min(s["t"] for s in spans)
    t_end = max(s["t"] + s["ms"] / 1000.0 for s in spans)
    wall_ms = max((s["ms"] for s in session), default=(t_end - t_start) * 1000.0)
    # beets closes every directory with a sentinel task whose only work is
    # `finalize` (pruning emptied folders); it is not an album.
    albums = {s["task"] for s in spans
              if s["kind"] == "task" and "task" in s and s["name"] != "finalize"}
    lookups = [s for s in spans if s["kind"] == "task" and s["name"] == "lookup"]

    out.append(f"=== run {run_id} ===")
    if meta:
        out.append(f"  argv: {' '.join(meta.get('argv') or [])}")
        out.append(f"  beets {meta.get('beets')}  threaded={meta.get('threaded')}  "
                   f"import={meta.get('import')}")
        out.append(f"  plugins: {', '.join(meta.get('plugins') or [])}")
    finished = "" if session else "  (no session record: run killed or still going)"
    rate = len(albums) / (wall_ms / 3_600_000.0) if wall_ms else 0
    out.append(f"  wall {fmt_s(wall_ms)}, {len(albums)} albums, "
               f"{rate:.0f} albums/hour, {len(lookups)} lookups{finished}")

    # 1. Pipeline stages: busy time per stage (the union of its spans).
    busy = defaultdict(list)
    for s in spans:
        if s["kind"] == "task" and s["name"] in _PIPELINE_STAGE:
            busy[_PIPELINE_STAGE[s["name"]]].append(s)
        elif s["kind"] == "stage":
            busy[f"plugin stage {s.get('plugin')}.{s['name']}"].append(s)
    out.append("")
    out.append("1. Pipeline stages (busy time; nearest 100% = bottleneck)")
    out.append(HEADER)
    stage_busy = {name: busy_ms(stage_spans) for name, stage_spans in busy.items()}
    for name, stage_spans in sorted(busy.items(), key=lambda kv: -stage_busy[kv[0]]):
        out.append(stats_row(name, [s["ms"] for s in stage_spans], wall_ms,
                             busy=stage_busy[name]))

    # fastart: art fetched on a pool, waited for by the files stage.
    art = defaultdict(list)
    for s in spans:
        if s["kind"] == "art":
            art[s["name"]].append(s)
    if art:
        out.append("")
        out.append("   album art (fastart): `wait` is what the files stage spent waiting for it")
        out.append(HEADER)
        for name in ("fetch", "wait"):
            if art.get(name):
                out.append(stats_row(f"art {name}", [s["ms"] for s in art[name]], wall_ms,
                                     busy=busy_ms(art[name])))
        found = defaultdict(int)
        for s in art.get("fetch", []):
            found[s.get("error") or s.get("match") or "(no art)"] += 1
        if found:
            out.append("   how fetched art was found: " + ", ".join(
                f"{k} {v}" for k, v in sorted(found.items(), key=lambda kv: -kv[1])))

    out.append("")
    out.append("   importer steps")
    out.append(HEADER)
    steps = defaultdict(list)
    for s in spans:
        if s["kind"] == "task":
            steps[s["name"]].append(s["ms"])
    for name, values in sorted(steps.items(), key=lambda kv: -sum(kv[1])):
        out.append(stats_row(name, values, wall_ms))
    interactive = meta and (meta.get("import") or {}).get("quiet") is False
    if interactive and steps.get("choose"):
        out.append("   NOTE: not a quiet run; `choose` includes time at the prompt.")

    # 2. Metadata sources, and which one each lookup waited on.
    sources, per_lookup = source_times(spans)
    if sources:
        out.append("")
        out.append("2. Metadata sources (run concurrently within one lookup)")
        out.append(HEADER)
        for key, values in sorted(sources.items(), key=lambda kv: -sum(kv[1])):
            out.append(stats_row(key, values))
        slowest = defaultdict(int)
        margin = defaultdict(float)
        for times in per_lookup.values():
            if not times:
                continue
            ranked = sorted(times.items(), key=lambda kv: -kv[1])
            slowest[ranked[0][0]] += 1
            runner_up = ranked[1][1] if len(ranked) > 1 else 0.0
            margin[ranked[0][0]] += ranked[0][1] - runner_up
        out.append("   slowest source per album (the one the lookup waited for):")
        for name, n in sorted(slowest.items(), key=lambda kv: -kv[1]):
            out.append(f"     {name:<20} {n:>6} albums; removing it alone would save "
                       f"up to {fmt_s(margin[name])} of lookup time")
        wins = defaultdict(int)
        for s in lookups:
            wins[s.get("best_source") or "(no candidate)"] += 1
        out.append("   best candidate's source per lookup:")
        for name, n in sorted(wins.items(), key=lambda kv: -kv[1]):
            out.append(f"     {name:<20} {n:>6}")

    # 3. HTTP by host.
    http = defaultdict(list)
    for s in spans:
        if s["kind"] == "http":
            http[s["name"]].append(s)
    if http:
        out.append("")
        out.append("3. HTTP by host (ms includes client-side rate-limit sleeps; "
                   "wire = inside the transport)")
        out.append(f"  {'host':<34} {'calls':>6} {'total':>8} {'wire':>8} "
                   f"{'p50':>7} {'p90':>7} {'max':>8}  statuses / errors")
        for host, calls in sorted(http.items(), key=lambda kv: -sum(c["ms"] for c in kv[1])):
            ms = [c["ms"] for c in calls]
            wire = sum(c.get("wire_ms", 0.0) for c in calls)
            statuses = defaultdict(int)
            for c in calls:
                statuses[c.get("err") or c.get("status")] += 1
            status_txt = " ".join(f"{k}:{v}" for k, v in
                                  sorted(statuses.items(), key=lambda kv: -kv[1]))
            out.append(f"  {host:<34} {len(calls):>6} {fmt_s(sum(ms)):>8} "
                       f"{fmt_s(wire):>8} {pct(ms, .5) / 1000:>6.2f}s "
                       f"{pct(ms, .9) / 1000:>6.2f}s {max(ms) / 1000:>7.2f}s  {status_txt}")
        http_by_parent = defaultdict(float)
        for s in spans:
            if s["kind"] == "http":
                http_by_parent[s.get("parent") or "(top level)"] += s["ms"]
        out.append("   HTTP time by caller:")
        for name, ms in sorted(http_by_parent.items(), key=lambda kv: -kv[1])[:top]:
            out.append(f"     {name:<40} {fmt_s(ms):>8}")

        bodies = defaultdict(list)
        for s in spans:
            if s["kind"] == "http_body":
                bodies[s["name"]].append(s)
        if bodies:
            out.append("   streamed bodies, read after the call returned "
                       "(fetchart's image downloads):")
            ranked_hosts = sorted(bodies.items(),
                                  key=lambda kv: -sum(r.get("bytes", 0) for r in kv[1]))
            for host, reads in ranked_hosts[:top]:
                total_bytes = sum(r.get("bytes", 0) for r in reads)
                out.append(f"     {host:<32} {len(reads):>6} bodies "
                           f"{total_bytes / 1_048_576:>8.1f} MB {fmt_s(sum(r['ms'] for r in reads)):>8}")
            rest = [r for _, reads in ranked_hosts[top:] for r in reads]
            if rest:
                # Cover Art Archive alone redirects to 200+ archive.org mirrors.
                out.append(f"     {f'{len(ranked_hosts) - top} more hosts':<32} {len(rest):>6} bodies "
                           f"{sum(r.get('bytes', 0) for r in rest) / 1_048_576:>8.1f} MB "
                           f"{fmt_s(sum(r['ms'] for r in rest)):>8}")

        limits = ratelimit_summary(spans)
        if limits:
            out.append("   rate-limit headers seen:")
            for host, summary in limits:
                out.append(f"     {host:<32} {summary}")

    sleeps = defaultdict(list)
    for s in spans:
        if s["kind"] == "sleep":
            sleeps[s["name"]].append(s["ms"])
    if sleeps:
        out.append("")
        out.append("   deliberate sleeps (backoff and rate limiting), by caller:")
        out.append(HEADER)
        for name, values in sorted(sleeps.items(), key=lambda kv: -sum(kv[1])):
            out.append(stats_row(name, values, wall_ms))

    # 4. Listeners, per-file work and image work.
    listeners = defaultdict(list)
    for s in spans:
        if s["kind"] == "listener":
            listeners[f"{s.get('plugin')} on {s['name']}"].append(s["ms"])
    items = defaultdict(list)
    for s in spans:
        if s["kind"] == "item":
            items[f"{s['name']} (from {s.get('parent') or '?'})"].append(s["ms"])
    images = defaultdict(list)
    for s in spans:
        if s["kind"] == "image":
            label = f"image {s['name']} [{s.get('backend')}]"
            if s.get("parent") in _IMAGE_METHODS:
                label += f" (inside {s['parent']})"
            images[label].append(s["ms"])
    if listeners or items or images:
        out.append("")
        out.append("4. Plugin listeners, per-file work and image work")
        out.append(HEADER)
        for key, values in sorted(listeners.items(), key=lambda kv: -sum(kv[1]))[:top]:
            out.append(stats_row(key, values, wall_ms))
        for key, values in sorted(items.items(), key=lambda kv: -sum(kv[1])):
            out.append(stats_row(key, values, wall_ms))
        for key, values in sorted(images.items(), key=lambda kv: -sum(kv[1])):
            out.append(stats_row(key, values, wall_ms))

    # 4b. Database transactions: who waited for beets' one DB lock, and what the
    # holders spent their time on.
    db = defaultdict(list)
    for s in spans:
        if s["kind"] == "db":
            db[s.get("parent") or "(top level)"].append(s)
    if db:
        out.append("")
        out.append("   database transactions by caller (wait = for beets' one DB lock, "
                   "held by another thread)")
        out.append(f"  {'caller':<34} {'count':>7} {'total':>8} {'wait':>8} {'sql':>8} "
                   f"{'commit':>8} {'stmts':>7} {'p50':>7} {'p90':>7}")
        for name, txs in sorted(db.items(), key=lambda kv: -sum(t["ms"] for t in kv[1])):
            ms = [t["ms"] for t in txs]
            out.append(
                f"  {name:<34} {len(txs):>7} {fmt_s(sum(ms)):>8} "
                f"{fmt_s(sum(t.get('wait_ms', 0.0) for t in txs)):>8} "
                f"{fmt_s(sum(t.get('stmt_ms', 0.0) for t in txs)):>8} "
                f"{fmt_s(sum(t.get('commit_ms', 0.0) for t in txs)):>8} "
                f"{sum(t.get('n_stmt', 0) for t in txs):>7} "
                f"{pct(ms, .5) / 1000:>6.2f}s {pct(ms, .9) / 1000:>6.2f}s")

    # 5. The slowest albums, end to end.
    per_album = defaultdict(lambda: {"album": "", "steps": defaultdict(float)})
    for s in spans:
        if s["kind"] in ("task", "stage") and s.get("task") in albums:
            entry = per_album[s["task"]]
            entry["album"] = s.get("album", "")
            label = s["name"] if s["kind"] == "task" else f"{s.get('plugin')}"
            entry["steps"][label] += s["ms"]
    ranked = sorted(per_album.values(), key=lambda e: -sum(e["steps"].values()))
    if ranked:
        out.append("")
        out.append(f"5. Slowest {min(top, len(ranked))} albums (sum of their steps)")
        for entry in ranked[:top]:
            steps_txt = ", ".join(f"{k} {v / 1000:.1f}s" for k, v in
                                  sorted(entry["steps"].items(), key=lambda kv: -kv[1])[:4])
            out.append(f"  {fmt_s(sum(entry['steps'].values())):>7}  {entry['album']}")
            out.append(f"           {steps_txt}")

    errors = [s for s in spans if s.get("err") and s["kind"] != "http"]
    if errors:
        out.append("")
        out.append("6. Spans that raised")
        counts = defaultdict(int)
        for s in errors:
            counts[(s["kind"], s.get("plugin") or "", s["name"], s["err"])] += 1
        for (kind, plugin, name, err), n in sorted(counts.items(), key=lambda kv: -kv[1]):
            out.append(f"  {n:>6}  {kind} {plugin} {name}: {err}")
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("files", nargs="+")
    parser.add_argument("--run", help="only this run id (default: every run, one report each)")
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args(argv)
    # Album paths are not ASCII; a Windows console's cp1252 would raise on them.
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

    meta, spans = load(args.files, args.run)
    by_run = defaultdict(list)
    for s in spans:
        by_run[s.get("run")].append(s)
    if not by_run:
        print("no spans found", file=sys.stderr)
        return 1
    ordered = sorted(by_run.items(), key=lambda kv: min(s["t"] for s in kv[1]))
    print("\n\n".join(run_report(run_id, meta.get(run_id), run_spans, args.top)
                      for run_id, run_spans in ordered))
    return 0


if __name__ == "__main__":
    sys.exit(main())
