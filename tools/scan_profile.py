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
                          and the album-id tiers. Unavoidable.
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
"""

from __future__ import annotations

import argparse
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
    args = parser.parse_args(argv)

    sys.path.insert(0, str(_REPO))
    import collectioninv

    if not args.music_root.is_dir():
        parser.error(f"--music-root is not a directory: {args.music_root}")

    ID3, NoHeader, _tqdm, MutagenFile = collectioninv.require_deps()
    root = args.music_root
    everything = collectioninv.list_artist_dirs(root)
    dirs = _sample(everything, args.limit)
    cap = args.cap if args.cap is not None else collectioninv.TRACK_SIGNAL_FILE_CAP

    phases = {name: _Timer(name) for name in
              ("signature", "sample-tags", "track-signal", "file-manifest")}
    whole = _Timer("inventory (all four)")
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
