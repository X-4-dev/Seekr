#!/usr/bin/env python3
#
# scrub-pn-tag.py - strip Platinum Notes' GEOB:PlatinumNotes frame from every
#                   MP3 under a directory. autotag.sh runs it on the inbox
#                   between the rclone move and whatlastgenre.
#
# Usage: scrub-pn-tag.py [-n] [-w N] [-h] ROOT
#
#   ROOT  directory to search recursively for *.mp3
#   -n    dry run: report what would be stripped, change nothing
#   -w N  files to process in parallel (default: 4)
#   -h    show this help
#
# Exit status: 0 when no file failed (unreadable tags are skipped, not failed);
#              1 when a file failed or ROOT is not a directory;
#              2 on bad arguments.
#
# Needs mutagen - run it with the beets venv's python, as autotag.sh does.
"""Recursively remove the GEOB:PlatinumNotes frame from MP3 files.

A file whose ID3 tag cannot be parsed is reported and left as it is, without
failing the run: the scrubber cannot strip it, and one bad file must not hold
the whole inbox back. beets reads tags with the same library and decides what
happens to it. Anything else that goes wrong (a failed write, a file that
cannot be opened) is an error, and the exit status is 1.
"""

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from itertools import repeat
from pathlib import Path

from mutagen.id3 import ID3, ID3NoHeaderError
from mutagen.id3 import error as ID3Error

KEY = "GEOB:PlatinumNotes"


class Unreadable(Exception):
    """The file's ID3 tag cannot be parsed, so it was left untouched."""


def strip(path, dry_run):
    try:
        tags = ID3(path, translate=False, load_v1=False)
    except ID3NoHeaderError:
        return False
    except ID3Error as e:
        # Only parse failures: mutagen raises the bare MutagenError, not
        # id3.error, when the file cannot be opened or read at all.
        raise Unreadable(e) from e
    if KEY not in tags:
        return False
    if tags.version < (2, 3, 0):
        raise ValueError(f"unsupported ID3v{'.'.join(map(str, tags.version))}")
    if dry_run:
        return True

    # mutagen regenerates ID3v1 from the v2 frames on save; keep the original bytes instead
    with open(path, "rb") as f:
        f.seek(0, 2)
        v1 = b""
        if f.tell() >= 128:
            f.seek(-128, 2)
            v1 = f.read()

    del tags[KEY]
    tags.save(path, v2_version=tags.version[1], v1=1)

    if v1[:3] == b"TAG":
        with open(path, "r+b") as f:
            f.seek(-128, 2)
            f.write(v1)
    return True


def try_strip(path, dry_run):
    """Run strip() in a worker, handing any exception back instead of raising."""
    try:
        return strip(path, dry_run), None
    except Exception as e:
        return False, e


def positive_int(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {n}")
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("-n", "--dry-run", action="store_true", help="report only, change nothing")
    ap.add_argument("-w", "--workers", type=positive_int, default=4,
                    help="files to process in parallel (default: %(default)s)")
    args = ap.parse_args()

    if not args.root.is_dir():
        sys.exit(f"Not a directory: {args.root}")

    paths = [p for p in sorted(args.root.rglob("*"))
             if p.suffix.lower() == ".mp3" and p.is_file()]

    # The work is mostly file I/O, which releases the GIL, so threads are enough.
    # map() yields in submission order, so the output stays sorted.
    changed = unreadable = errors = 0
    pool = ThreadPoolExecutor(max_workers=args.workers)
    try:
        results = pool.map(try_strip, paths, repeat(args.dry_run))
        for path, (stripped, err) in zip(paths, results):
            if isinstance(err, Unreadable):
                unreadable += 1
                print(f"SKIPPED (unreadable ID3 tag, left as-is): {path}: {err}", file=sys.stderr)
            elif err is not None:
                errors += 1
                print(f"ERROR: {path}: {err}", file=sys.stderr)
            elif stripped:
                changed += 1
                print(f"{'would strip' if args.dry_run else 'stripped'}: {path}")
    finally:
        # On Ctrl-C or a dead stdout, drop the queued files rather than
        # draining them: only the ones already in flight get finished.
        pool.shutdown(cancel_futures=True)
    scanned = len(paths)

    print(f"\n{scanned} scanned, {changed} {'to strip' if args.dry_run else 'stripped'}, "
          f"{unreadable} unreadable, {errors} errors")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
