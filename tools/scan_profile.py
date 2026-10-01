"""Where a collection scan's per-folder time actually goes.

`tools/scan_dryrun.py` answers "how long would a full scan take". When the
answer is "too long", this answers the next question: **which part**. It times
the four things `collectioninv.inventory_for_artist_dir` does to every artist
directory, separately, on the real collection.

That split matters because the four are not equal and not equally necessary:

  * `album_signature`   - one rglob + a stat per audio file. Feeds
                          `--incremental`, so it is what makes the SECOND run
                          cheap. Unavoidable.
  * sample-file tags    - ONE mutagen open per album. Feeds artist identity
                          and the album-id tiers. Unavoidable for an album
                          the scan will match -- but NOT for one an
                          incremental scan skips as unchanged, which the
                          server drops before reading a single field.
  * `read_track_signal` - up to TRACK_SIGNAL_FILE_CAP (24) mutagen opens PER
                          ALBUM, decoding each header for its duration. Its
                          own docstring calls it "THE EXPENSIVE ONE", and it
                          is read unconditionally -- but its only consumer is
                          `collectionscan._reference_set_from_inventory`,
                          which is called only from `_add_resolved`. A folder
                          that binds to an artist the library already holds
                          discards every byte of it, and so does any run with
                          `add_artists=False`.
  * `read_album_files`  - one os.walk + a stat per file. Feeds the DB manifest
                          the remote backend serves listings from.

Read-only and needs no database and no server: it only reads the collection.

    python -m tools.scan_profile --music-root /music --limit 60

In the collection-agent image, with the repo mounted (the image carries the
Python deps; the repo carries the code):

    docker run --rm -v "$PWD":/src -w /src -v /mnt/music:/music:ro \\
      -e PYTHONPATH=/src <agent-image> \\
      python -m tools.scan_profile --music-root /music --limit 60

`--incremental-noop` answers a different question: what does one artist folder
cost the agent on an incremental scan where NOTHING changed? That is the common
case -- most of the collection is unchanged on most runs -- and it is not the
sum of the phases above, because the inventory skips work for an album still
at its known signature. It times the real `inventory_for_artist_dir` call the
agent makes, handed every album's own signature as known, and reports the JSON
payload that would cross the tailnet:

    python -m tools.scan_profile --music-root /music --limit 200 --incremental-noop

It is a FLOOR, not a forecast. It treats every album as known, but a real
incremental run caches only MATCHED albums (retry-on-no-match), so unmatched
albums are read in full on every run and cost more than this shows. How many
there are is the scoping handoff's option 3 measurement, read from a real
run's stats, not from here.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent


class _Timer:
    """Accumulated wall-clock for one named phase."""

    def __init__(self, name: str):
        self.name = name
        self.total = 0.0
        self.calls = 0

    def __enter__(self):
        self._started = time.monotonic()
        return self

    def __exit__(self, *exc):
        self.total += time.monotonic() - self._started
        self.calls += 1
        return False


def _sample(dirs: list, limit: int) -> list:
    """`limit` folders spread EVENLY across the collection, not the first N.

    The first N alphabetically is a biased sample in exactly the way that
    matters here: album counts and file counts cluster by artist, and the head
    of the alphabet is not representative of a library whose cost is dominated
    by its largest folders. Striding keeps the sample deterministic -- two runs
    on the same collection profile the same folders -- where sampling at random
    would make an A/B comparison noise.
    """
    if limit <= 0 or limit >= len(dirs):
        return list(dirs)
    stride = len(dirs) / limit
    return [dirs[int(i * stride)] for i in range(limit)]


def _incremental_noop(collectioninv, root: Path, dirs: list,
                      total_dirs: int) -> int:
    """Time the agent's inventory call on a run where nothing changed.

    Each folder's signatures are computed FIRST, untimed: on a real run they
    arrive from the server's cache, so computing them is not part of the cost
    being measured. The timed call is then exactly the agent's -- no track
    signal, track tags on, every album known -- and its JSON is what would be
    shipped back.
    """
    whole = _Timer("inventory")
    albums = 0
    payload_bytes = 0
    for n, reldir in enumerate(dirs, 1):
        artist_dir = root / reldir
        try:
            album_dirs = sorted(
                d for d in artist_dir.iterdir()
                if d.is_dir() and not d.name.startswith("."))
        except OSError:
            continue
        known = {}
        for album_dir in album_dirs:
            sig = collectioninv.album_signature(album_dir)
            if sig is not None:
                known[album_dir.relative_to(root).as_posix()] = sig
        with whole:
            inv = collectioninv.inventory_for_artist_dir(
                root, reldir, with_track_signal=False, with_track_tags=True,
                known_signatures=known)
        albums += len(inv.albums)
        payload_bytes += len(json.dumps(collectioninv.inventory_to_json(inv)))
        if n % 10 == 0:
            print(f"  {n}/{len(dirs)}  {whole.total:.1f}s", file=sys.stderr)

    if not albums:
        print("no albums found under the sampled folders", file=sys.stderr)
        return 1
    folders = len(dirs)
    print()
    print(f"incremental, nothing changed: {folders} of {total_dirs} artist "
          f"folders, {albums} albums")
    print(f"total {whole.total:.2f}s "
          f"({whole.total / folders * 1000:.1f}ms per artist folder, "
          f"{whole.total / albums * 1000:.1f}ms per album)")
    print(f"payload {payload_bytes:,} bytes "
          f"({payload_bytes / folders:,.0f} per folder, "
          f"{payload_bytes / albums:,.0f} per album)")
    projected = whole.total / folders * total_dirs
    print(f"projected over all {total_dirs} folders at one worker: "
          f"{projected / 60:.1f} min")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--music-root", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=60,
                        help="how many artist folders to profile (default 60, "
                             "spread evenly across the collection)")
    parser.add_argument("--cap", type=int, default=None,
                        help="override TRACK_SIGNAL_FILE_CAP for the "
                             "track-signal phase, to see how the cost scales "
                             "with it. Does not change the scan.")
    parser.add_argument("--incremental-noop", action="store_true",
                        help="time the agent's whole inventory call for an "
                             "incremental scan where nothing changed, plus "
                             "its payload size, instead of the phases")
    args = parser.parse_args(argv)

    sys.path.insert(0, str(_REPO))
    import collectioninv

    if not args.music_root.is_dir():
        parser.error(f"--music-root is not a directory: {args.music_root}")

    ID3, NoHeader, _tqdm, MutagenFile = collectioninv.require_deps()
    root = args.music_root
    everything = collectioninv.list_artist_dirs(root)
    dirs = _sample(everything, args.limit)
    if args.incremental_noop:
        return _incremental_noop(collectioninv, root, dirs, len(everything))
    cap = args.cap if args.cap is not None else collectioninv.TRACK_SIGNAL_FILE_CAP

    phases = {name: _Timer(name) for name in
              ("signature", "sample-tags", "track-signal", "file-manifest")}
    whole = _Timer("inventory (all four)")
    # The three traversals walk_album replaced, against walk_album itself.
    # `pick` is first_audio_file alone, which sample-tags also contains.
    pick = _Timer("sample pick")
    single = _Timer("single-walk")
    albums = 0
    files = 0

    print(f"profiling {len(dirs)} of {len(everything)} artist folders "
          f"(track-signal cap {cap})", file=sys.stderr)

    for n, reldir in enumerate(dirs, 1):
        artist_dir = root / reldir
        with whole:
            try:
                album_dirs = sorted(
                    d for d in artist_dir.iterdir()
                    if d.is_dir() and not d.name.startswith("."))
            except OSError:
                continue
            for album_dir in album_dirs:
                with phases["signature"]:
                    signature = collectioninv.album_signature(album_dir)
                if signature is None:
                    continue
                albums += 1
                with phases["sample-tags"]:
                    with pick:
                        sample = collectioninv.first_audio_file(album_dir)
                    if sample is not None:
                        collectioninv.read_file_tags(
                            sample, ID3, NoHeader, MutagenFile)
                with phases["track-signal"]:
                    collectioninv.read_track_signal(
                        album_dir, MutagenFile, max_files=cap)
                with phases["file-manifest"]:
                    manifest = collectioninv.read_album_files(album_dir)
                files += len(manifest)
        # Outside `whole`, so the total above still means what it did. Runs
        # AFTER the three on a cache they warmed -- the same warmth the
        # three themselves enjoyed after the first of them.
        for album_dir in album_dirs:
            with single:
                collectioninv.walk_album(album_dir)
        if n % 10 == 0:
            print(f"  {n}/{len(dirs)}  {whole.total:.1f}s", file=sys.stderr)

    if not albums:
        print("no albums found under the sampled folders", file=sys.stderr)
        return 1

    print()
    print(f"{len(dirs)} artist folders, {albums} albums, {files} files")
    print(f"total {whole.total:.1f}s "
          f"({whole.total / len(dirs):.3f}s per artist folder, "
          f"{whole.total / albums * 1000:.0f}ms per album)")
    print()
    print(f"{'phase':16} {'seconds':>9} {'share':>7} {'ms/album':>10}")
    accounted = sum(t.total for t in phases.values())
    for timer in phases.values():
        share = (timer.total / accounted * 100) if accounted else 0
        print(f"{timer.name:16} {timer.total:9.1f} {share:6.1f}% "
              f"{timer.total / albums * 1000:9.0f}")
    print()
    three = (phases["signature"].total + pick.total
             + phases["file-manifest"].total)
    print(f"the three walks (signature + sample pick + manifest): "
          f"{three:.2f}s; walk_album, which replaces them: "
          f"{single.total:.2f}s")
    print()

    signal = phases["track-signal"].total
    if accounted:
        pct = signal / accounted * 100
        print(f"track-signal is {pct:.0f}% of the per-folder work.")
        print("Its ONLY consumer is collectionscan._reference_set_from_inventory,")
        print("called only from _add_resolved, so it is discarded entirely for")
        print("every folder that binds to an artist the library already holds,")
        print("and for every run with add_artists=False.")
        remaining = whole.total - signal
        print(f"Without it the same sample would be ~{remaining:.1f}s "
              f"({remaining / len(dirs):.3f}s per folder), i.e. roughly "
              f"{100 - pct:.0f}% of the current estimate.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
