#!/usr/bin/env python3
#
# strip-census-tags.py - strip the extraneous tag keys a tag-census.py census
#                        found (the ones its plain `report` lists) from the
#                        MP3s that carry them, and update the census to match.
#
# Usage: strip-census-tags.py [-n] [-w N] [--key KEY]... [--keep KEY]... [--limit N] DB
#
#   DB          the census tag-census.py scan wrote; its paths are the files
#   -n          dry run: report what would be stripped, change nothing
#   -w N        files to process in parallel (default: 16 - the work is seek-bound)
#   --key KEY   strip only this key (repeatable; as the report prints it).
#               Default: every key the report marks EXTRA
#   --keep KEY  never strip this key (repeatable)
#   --limit N   stop after N files (for a trial run)
#
# Keys are the census's: an ID3v2 frame (TLEN, TXXX:<desc>, COMM:<desc>, ...),
# UNKNOWN:<id> for a frame mutagen cannot parse, and the pseudo-keys ID3v1
# (the 128-byte trailer) and APEv2 (an APE tag). A key beets writes is refused:
# `beet write` owns it and stripping it would lose data.
#
# Each file is re-read before it is changed, so a file edited since the census
# only loses the target keys it still carries. After a change the file is
# censused again and its census rows replaced, so `tag-census.py report` shows
# what is left. A file's ID3v2 version is kept, as is an ID3v1 trailer that is
# not a target (byte for byte - mutagen would regenerate it from the v2 frames).
#
# Run it with the beets venv's python, as for tag-census.py: the beets key map
# comes from the installed mediafile.
#
# Exit status: 0 when no file failed (unreadable tags and vanished files are
#              skipped, not failed); 1 when a file failed or a stripped key
#              was still there afterwards; 2 on bad arguments.
"""Strip the extraneous tag keys a tag-census.py census found."""

import argparse
import importlib.util
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from itertools import repeat
from pathlib import Path

from mutagen.apev2 import delete as delete_ape
from mutagen.id3 import ID3, ID3NoHeaderError
from mutagen.id3 import error as ID3Error

_spec = importlib.util.spec_from_file_location(
    "tag_census", Path(__file__).with_name("tag-census.py"))
census = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(census)


class Unreadable(Exception):
    """The file's ID3v2 tag cannot be parsed, so it was left untouched."""


def strip(path, targets, dry_run):
    """Strip the target keys path carries now. Returns (keys stripped, census
    of the file afterwards or None when nothing changed)."""
    present = targets.intersection(census.trailer_keys(path))
    try:
        tags = ID3(path, translate=False, load_v1=False)
    except ID3NoHeaderError:
        tags = None
    except ID3Error as e:
        # Only parse failures: mutagen raises the bare MutagenError, not
        # id3.error, when the file cannot be opened or read at all.
        raise Unreadable(e) from e

    frames, unknown = [], []
    if tags is not None:
        for hashkey, frame in tags.items():
            if census.frame_key(frame) in targets:
                frames.append(hashkey)
                present.add(census.frame_key(frame))
        for raw in tags.unknown_frames:
            k = "UNKNOWN:" + raw[:4].decode("latin-1")
            if k in targets:
                unknown.append(raw)
                present.add(k)
    if not present or dry_run:
        return sorted(present), None

    if frames or unknown:
        if tags.version < (2, 3, 0):
            raise ValueError(f"unsupported ID3v{'.'.join(map(str, tags.version))}")
        # mutagen regenerates ID3v1 from the v2 frames on save; put the original bytes back
        v1 = last_128(path)
        for hashkey in frames:
            del tags[hashkey]
        # Unknown frames are written back as raw bytes when the version is kept.
        tags.unknown_frames = [raw for raw in tags.unknown_frames if raw not in unknown]
        tags.save(path, v2_version=tags.version[1], v1=1)
        if v1[:3] == b"TAG":
            with open(path, "r+b") as f:
                f.seek(-128, 2)
                f.write(v1)

    # The APE tag sits before the ID3v1 trailer; mutagen cuts out only its bytes.
    if "APEv2" in present:
        delete_ape(path)
    if "ID3v1" in present and last_128(path)[:3] == b"TAG":
        with open(path, "r+b") as f:
            f.truncate(os.fstat(f.fileno()).st_size - 128)

    after = census.read(path)
    left = present.intersection(after[4])
    if left:
        raise RuntimeError(f"still carries {', '.join(sorted(left))} after stripping")
    return sorted(present), after


def last_128(path):
    with open(path, "rb") as f:
        f.seek(0, 2)
        if f.tell() < 128:
            return b""
        f.seek(-128, 2)
        return f.read()


def try_strip(path, targets, dry_run):
    """Run strip() in a worker, handing any exception back instead of raising."""
    try:
        return strip(path, targets, dry_run), None
    except Exception as e:
        return None, e


def choose_targets(conn, args):
    """The keys to strip: --key's or every EXTRA key, less --keep's."""
    known = [k for (k,) in conn.execute("SELECT key FROM keys")]
    exact, desc = census.beets_keys()
    owned = {k for k in known if census.is_beets(k, exact, desc)}
    if args.key:
        unknown = sorted(set(args.key) - set(known))
        if unknown:
            sys.exit(f"Not in the census: {', '.join(unknown)}")
        refused = sorted(set(args.key) & owned)
        if refused:
            sys.exit(f"beets writes {', '.join(refused)} - refusing to strip")
        targets = set(args.key)
    else:
        targets = set(known) - owned
    return targets - set(args.keep or ())


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("db")
    ap.add_argument("-n", "--dry-run", action="store_true", help="report only, change nothing")
    ap.add_argument("-w", "--workers", type=census.positive_int, default=16,
                    help="files to process in parallel (default: %(default)s)")
    ap.add_argument("--key", action="append", help="strip only this key (repeatable)")
    ap.add_argument("--keep", action="append", help="never strip this key (repeatable)")
    ap.add_argument("--limit", type=census.positive_int, help="stop after N files")
    args = ap.parse_args()

    if not Path(args.db).is_file():
        sys.exit(f"No such census: {args.db}")
    conn = census.connect(args.db)
    targets = choose_targets(conn, args)
    if not targets:
        sys.exit("Nothing to strip")

    marks = ",".join("?" * len(targets))
    paths = [p for (p,) in conn.execute(
        "SELECT f.path FROM files f WHERE f.id IN (SELECT fk.file_id FROM file_keys fk "
        f"JOIN keys k ON k.id = fk.key_id WHERE k.key IN ({marks})) ORDER BY f.path",
        sorted(targets))]
    if args.limit:
        paths = paths[:args.limit]
    print(f"{len(targets)} keys to strip from {len(paths)} files", file=sys.stderr)

    key_ids = dict(conn.execute("SELECT key, id FROM keys"))
    tally = {}
    changed = unreadable = vanished = errors = 0
    # The work is mostly file I/O, which releases the GIL, so threads are enough.
    # map() yields in submission order, so the output stays sorted.
    pool = ThreadPoolExecutor(max_workers=args.workers)
    try:
        results = pool.map(try_strip, paths, repeat(targets), repeat(args.dry_run))
        for path, (result, err) in zip(paths, results):
            if isinstance(err, Unreadable):
                unreadable += 1
                print(f"SKIPPED (unreadable ID3 tag, left as-is): {path}: {err}", file=sys.stderr)
                continue
            if isinstance(err, FileNotFoundError):
                vanished += 1
                print(f"SKIPPED (gone; tag-census.py scan --refresh drops it): {path}",
                      file=sys.stderr)
                continue
            if err is not None:
                errors += 1
                print(f"ERROR: {path}: {err}", file=sys.stderr)
                continue
            stripped, after = result
            if not stripped:
                continue
            changed += 1
            for k in stripped:
                tally[k] = tally.get(k, 0) + 1
            print(f"{'would strip' if args.dry_run else 'stripped'}: {path}: {', '.join(stripped)}")
            if after is not None:
                census.store(conn, key_ids, path, after)
                if changed % 1000 == 0:
                    conn.commit()
    finally:
        # Keep the census in step with the files already changed, even on Ctrl-C.
        conn.commit()
        # On Ctrl-C or a dead stdout, drop the queued files rather than
        # draining them: only the ones already in flight get finished.
        pool.shutdown(cancel_futures=True)
        conn.close()

    print()
    for k, n in sorted(tally.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"{n:>9}  {k}")
    print(f"\n{len(paths)} files, {changed} {'to strip' if args.dry_run else 'stripped'}, "
          f"{unreadable} unreadable, {vanished} gone, {errors} errors")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
