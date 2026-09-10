"""Run the real collection scan against a snapshot, writing nothing.

This exists to close the one thing the CLI deprecation never measured: **what a
full scan actually costs**. The P6 differential compared 578 album directories
and proved the new scan agrees with the old one, but it drove only the two
artist-scoped match tiers and it ran on a subset. Wall-clock, memory, and the
behaviour of the whole run at collection scale were inferred from code.

Everything here is read-only by construction:

  * the database is a SNAPSHOT you supply, never the live one;
  * `dry_run=True`, so no ownership, manifest, genre or signature write happens
    -- and `add_artists` is refused outright, because adding an artist is the
    one thing a dry run cannot fake;
  * the music is expected to be mounted `:ro`.

It needs **no running Seekr server**. That is the point: it can be run while the
server is down, mid-migration, or on a host that has the collection but not the
app.

    python -m tools.scan_dryrun --music-root /music --db snapshot.db

Typical, in the collection-agent image with the repo mounted:

    docker run --rm -v "$PWD":/src -w /src -v /mnt/music:/music:ro \\
      -e PYTHONPATH=/src <agent-image> \\
      python -m tools.scan_dryrun --music-root /music --db /src/snapshot.db
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent


def _peak_rss_mb():
    """Peak resident set size in MiB, or None where it cannot be read.

    `resource` is Unix-only and the units differ by platform: Linux reports
    kilobytes, macOS bytes. Both images are Linux, so the common case is exact
    and everything else degrades to "not measured" rather than to a wrong
    number.
    """
    try:
        import resource
    except ImportError:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / 1024, 1) if sys.platform != "darwin" else round(
        peak / (1024 * 1024), 1)


class _Timing:
    """Wall-clock per artist folder, from the scan's own progress callback.

    `run_scan` reports `(done, total)` and processes folders in the order
    `list_artist_dirs` returned them, so tick *i* closes folder *i-1*. That
    alignment only holds at `workers=1`, which is why a timing run defaults
    there -- and why `--workers` above 1 suppresses the per-folder table rather
    than printing numbers that are quietly wrong.
    """

    def __init__(self, dirs, per_folder: bool):
        self._dirs = dirs
        self._per_folder = per_folder
        self._last = time.monotonic()
        self.durations: list = []
        self.started = time.monotonic()
        self._reported = 0

    def __call__(self, done: int, total: int) -> None:
        now = time.monotonic()
        if done and self._per_folder and done <= len(self._dirs):
            self.durations.append((now - self._last, self._dirs[done - 1]))
        self._last = now
        # A long run needs to look alive. Every 100 folders, or every 5% for a
        # small collection, whichever is more frequent.
        step = max(1, min(100, total // 20 or 1))
        if done and done % step == 0 and done != self._reported:
            self._reported = done
            elapsed = now - self.started
            rate = done / elapsed if elapsed else 0
            remaining = (total - done) / rate if rate else 0
            print(f"  {done}/{total} folders  {elapsed / 60:.1f} min elapsed"
                  f"  ~{remaining / 60:.1f} min left", file=sys.stderr)


def _upstream_reachable(db, storage_backend, dirs) -> dict:
    """How many albums would reach each tier that costs an upstream call.

    Two tiers do: the cross-namespace `xref_bridge` (one MusicBrainz
    release-group lookup) and the `tag_id` tier's second rung (one MB release
    lookup, or a Deezer AND a Discogs one for a numeric id). A dry run makes
    neither, because it is given no source registry -- so these two numbers are
    the whole of what its wall-clock CANNOT tell you, and they are the
    difference between "the untested tiers are theoretical here" and "they
    dominate the run".

    Deliberately estimates, and cheap. `xref` counts albums carrying a real
    MusicBrainz release-group tag; `tag_id` counts albums carrying an album id
    but NO release-group id that already matches (rung 1a answers those for
    free). Both would additionally require the cheaper tiers to have missed,
    which this does not re-derive -- so both are upper bounds.
    """
    import collectioninv
    import collectionscan

    counts = {"xref": 0, "tag_id": 0}
    for n, reldir in enumerate(dirs, 1):
        try:
            # WITHOUT the track signal. This walk reads mb_release_group_ids
            # and tag_album_ids and nothing else -- and leaving it to default
            # meant this second pass paid the ~87% per-folder cost the main
            # pass had just stopped paying, single-threaded, turning a
            # 3-minute estimate into a 10-hour one that looked like a hang.
            inv = storage_backend.inventory(reldir, with_track_signal=False)
        except OSError:
            continue
        if n % 500 == 0:
            print(f"  counted {n}/{len(dirs)} folders", file=sys.stderr)
        if collectionscan.is_blocked_dir(db, inv.name):
            continue
        tag_ids = sorted({tid for a in inv.albums for tid in a.artist_ids})
        if not collectionscan._artist_ids_by_name(db, inv.name, tag_ids):
            continue
        for obs in inv.albums:
            if any(collectioninv.classify_id(rg) == "musicbrainz"
                   for rg in obs.mb_release_group_ids):
                counts["xref"] += 1
            if obs.tag_album_ids and not obs.mb_release_group_ids:
                counts["tag_id"] += 1
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--music-root", required=True, type=Path)
    parser.add_argument("--db", required=True,
                        help="a SNAPSHOT database. Never the live one — this "
                             "opens it read-write even though it writes "
                             "nothing, and a scan is not what you want holding "
                             "a lock on production.")
    parser.add_argument("--incremental", action="store_true",
                        help="exercise the signature-cache path. On a fresh "
                             "snapshot the cache is empty, so the first run is "
                             "full either way.")
    parser.add_argument("--workers", type=int, default=1,
                        help="default 1, because per-folder timings are only "
                             "meaningful serially")
    parser.add_argument("--limit", type=int,
                        help="stop after N artist folders, for a quick probe")
    parser.add_argument("--no-diagnose", action="store_true",
                        help="skip the no-match cause classifier (it re-walks "
                             "candidates by similarity, so it is the expensive "
                             "part of a diagnostic run)")
    parser.add_argument("--count-xref-reachable", action="store_true",
                        help="also estimate how many albums would reach the "
                             "two tiers that cost an upstream call, which a "
                             "dry run cannot exercise. Costs a second walk.")
    parser.add_argument("--out", type=Path,
                        help="write the full summary as JSON")
    args = parser.parse_args(argv)

    sys.path.insert(0, str(_REPO))
    import collectionscan
    import storage
    from db import Database

    if not args.music_root.is_dir():
        parser.error(f"--music-root is not a directory: {args.music_root}")
    if not Path(args.db).is_file():
        parser.error(f"--db is not a file: {args.db}")

    db = Database(args.db)
    backend = storage.LocalStorage(args.music_root)

    dirs = backend.list_artist_dirs()
    if args.limit:
        dirs = dirs[:args.limit]
        # LocalStorage has no subset hook, so scope the walk by wrapping it.
        # Only list_artist_dirs is overridden: inventory() must stay the real
        # one or the run stops measuring what it claims to.
        class _Scoped:
            def __init__(self, inner, names):
                self._inner, self._names = inner, names

            def available(self):
                return self._inner.available()

            def list_artist_dirs(self):
                return list(self._names)

            def inventory(self, reldir, *, with_track_signal=True):
                return self._inner.inventory(
                    reldir, with_track_signal=with_track_signal)

        backend = _Scoped(backend, dirs)

    print(f"scanning {len(dirs)} artist folder(s) under {args.music_root}",
          file=sys.stderr)
    print("DRY RUN — nothing is written, no artists are added, no upstream "
          "calls are made", file=sys.stderr)
    print("      so the two tiers that DO cost a call — the MusicBrainz "
          "bridge and the album-id tier — do not run. --count-xref-reachable "
          "estimates how much this run is therefore not timing.",
          file=sys.stderr)

    timing = _Timing(dirs, per_folder=(args.workers == 1))
    started = time.monotonic()
    summary = collectionscan.run_scan(
        None, db, backend,
        dry_run=True,
        # Refused, not merely defaulted off: adding an artist writes rows and
        # spends rate-limited source calls, which is the opposite of what this
        # tool is for. run_scan gates adds on `not dry_run` too; this is the
        # second lock.
        add_artists=False,
        incremental=args.incremental,
        workers=args.workers,
        diagnose=not args.no_diagnose,
        progress=timing,
    )
    elapsed = time.monotonic() - started

    stats = summary.get("stats", {})
    tiers = {k[len("albums_matched_via_"):]: v for k, v in stats.items()
             if k.startswith("albums_matched_via_")}
    albums = sum(tiers.values()) + stats.get("albums_not_matched", 0)

    report = {
        "artist_dirs": summary.get("artist_dirs"),
        "albums_seen": albums,
        "elapsed_seconds": round(elapsed, 1),
        "seconds_per_artist_dir": (
            round(elapsed / summary["artist_dirs"], 3)
            if summary.get("artist_dirs") else None),
        "peak_rss_mb": _peak_rss_mb(),
        "tiers": dict(sorted(tiers.items())),
        "no_match_causes": summary.get("no_match_causes", {}),
        "unmatched_total": summary.get("unmatched_total"),
        "fallback_total": summary.get("fallback_total"),
        "degraded_counts": summary.get("degraded_counts", {}),
        "stats": dict(sorted(stats.items())),
    }

    slowest = sorted(timing.durations, reverse=True)[:10]
    report["slowest_folders"] = [
        {"reldir": name, "seconds": round(secs, 2)} for secs, name in slowest]

    print()
    print(f"{report['artist_dirs']} artist folders, {albums} albums, "
          f"{elapsed / 60:.1f} min "
          f"({report['seconds_per_artist_dir']}s per folder)")
    if report["peak_rss_mb"]:
        print(f"peak RSS: {report['peak_rss_mb']} MiB")
    print()
    print("Matched by tier:")
    for tier, n in report["tiers"].items() or ():
        print(f"  {tier:16} {n}")
    print(f"  {'(no match)':16} {stats.get('albums_not_matched', 0)}")
    if report["no_match_causes"]:
        print()
        print("Why albums matched nothing:")
        for cause, n in report["no_match_causes"].items():
            print(f"  {cause:24} {n}")
    if slowest:
        print()
        print("Slowest folders — one mega-catalogue artist can dominate a run:")
        for secs, name in slowest:
            print(f"  {secs:8.2f}s  {name}")
    if report["degraded_counts"]:
        print()
        print("Folders the scan could not complete:", report["degraded_counts"])

    def _write_out() -> None:
        if args.out:
            args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(f"\nwrote {args.out}", file=sys.stderr)

    # EVERYTHING ABOVE IS PRINTED AND SAVED BEFORE THE OPTIONAL SECOND WALK.
    # The reachability count used to run before any of it, so a Ctrl-C during
    # that walk -- or an operator who reasonably assumed a silent process was
    # hung -- threw away a completed scan's entire measurement. An optional
    # extra must never gate the result you actually came for.
    _write_out()

    if args.count_xref_reachable:
        print()
        print("counting albums that would reach the upstream tiers (a second "
              "walk; Ctrl-C is safe, the numbers above are already saved)…",
              file=sys.stderr)
        reachable = _upstream_reachable(db, backend, dirs)
        report["xref_reachable_estimate"] = reachable["xref"]
        report["tag_id_reachable_estimate"] = reachable["tag_id"]
        print()
        print("Albums that would reach a tier this run could not exercise:")
        print(f"  cross-namespace bridge  {reachable['xref']}"
              "   (one MusicBrainz release-group lookup each)")
        print(f"  album-id tier           {reachable['tag_id']}"
              "   (one MB release lookup, or a Deezer AND a Discogs one)")
        print("  Upper bounds: both also require the cheaper tiers to have "
              "missed.")
        _write_out()

    # Non-zero when nothing was walked, so a mis-pointed --music-root cannot
    # pass for a fast clean run.
    return 2 if not summary.get("artist_dirs") else 0


if __name__ == "__main__":
    raise SystemExit(main())
