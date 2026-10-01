#!/usr/bin/env python3
"""Recursively remove the GEOB:PlatinumNotes frame from MP3 files."""

import argparse
import sys
from pathlib import Path

from mutagen.id3 import ID3, ID3NoHeaderError

KEY = "GEOB:PlatinumNotes"


def strip(path, dry_run):
    try:
        tags = ID3(path, translate=False, load_v1=False)
    except ID3NoHeaderError:
        return False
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


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("-n", "--dry-run", action="store_true", help="report only, change nothing")
    args = ap.parse_args()

    if not args.root.is_dir():
        sys.exit(f"Not a directory: {args.root}")

    changed = errors = scanned = 0
    for path in sorted(args.root.rglob("*")):
        if path.suffix.lower() != ".mp3" or not path.is_file():
            continue
        scanned += 1
        try:
            if strip(path, args.dry_run):
                changed += 1
                print(f"{'would strip' if args.dry_run else 'stripped'}: {path}")
        except Exception as e:
            errors += 1
            print(f"ERROR: {path}: {e}", file=sys.stderr)

    print(f"\n{scanned} scanned, {changed} {'to strip' if args.dry_run else 'stripped'}, {errors} errors")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
