#!/usr/bin/env python3
#
# tag-census.py - record which tags every MP3 under a directory carries, so
#                 the ones beets did not write can be found and scrubbed.
#
# Usage: tag-census.py scan [-w N] [--refresh] ROOT DB
#        tag-census.py report [--all] [--key KEY] [--limit N] DB
#
#   scan    read the ID3 tag of every *.mp3 under ROOT into the SQLite file DB.
#           Read-only on the music. Resumes: a path already in DB is skipped.
#     -w N        files to read in parallel (default: 16 - the work is seek-bound)
#     --refresh   also re-read files whose size or mtime changed since they were
#                 recorded, and drop rows for files no longer under ROOT
#   report  print every tag key with its file count, extraneous keys first.
#     --all       include the keys beets writes
#     --key KEY   instead, list the files carrying KEY (as the report prints it)
#     --limit N   with --key, stop after N files (default: all)
#
# A key is the frame ID plus, for frames that can repeat under different names,
# that name: TXXX:<desc>, COMM:<desc>, USLT:<desc>, GEOB:<desc>, WXXX:<desc>,
# UFID:<owner>, PRIV:<owner>, POPM:<email>. Two pseudo-keys mark tags outside
# the ID3v2 block: ID3v1 (the 128-byte trailer) and APEv2 (an APE tag, usually
# left by mp3gain). A frame mutagen cannot parse is recorded as UNKNOWN:<id>.
#
# "beets" in the report means mediafile, the library beets writes tags with,
# maps the key to a field - so `beet write` owns it and scrubbing it would lose
# data. The map is read from the installed mediafile, so run this with the
# beets venv's python, as autotag.sh does with scrub-pn-tag.py. Fields that a
# beets plugin registers at runtime (add_media_field) are not in that map.
#
# Exit status: 0 when no file failed; 1 when a file failed or ROOT is not a
#              directory; 2 on bad arguments.
"""Census of the ID3 tags on every MP3 under a directory."""

import argparse
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mutagen.id3 import ID3, ID3NoHeaderError
from mutagen.id3 import error as ID3Error

# Frames that may appear several times, told apart by this attribute.
QUALIFIER = {
    "TXXX": "desc", "WXXX": "desc", "COMM": "desc", "USLT": "desc",
    "SYLT": "desc", "GEOB": "desc", "UFID": "owner", "PRIV": "owner",
    "POPM": "email",
}

# ID3v2.3 frames that mutagen turns into the v2.4 frame mediafile names, on
# read and back again on a v2.3 save - beets owns them as much as the v2.4 one.
V23_ALIASES = {"TYER": "TDRC", "TDAT": "TDRC", "TIME": "TDRC",
               "TORY": "TDOR", "IPLS": "TIPL"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id      INTEGER PRIMARY KEY,
    path    TEXT NOT NULL UNIQUE,
    size    INTEGER,
    mtime   INTEGER,
    version TEXT,   -- '2.3.0', '2.4.0', ...; NULL when there is no ID3v2 tag
    error   TEXT    -- why the tag could not be read; NULL when it could
);
CREATE TABLE IF NOT EXISTS keys (
    id  INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS file_keys (
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    key_id  INTEGER NOT NULL REFERENCES keys(id),
    n       INTEGER NOT NULL,   -- how many frames of this key the file has
    PRIMARY KEY (file_id, key_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS file_keys_key ON file_keys(key_id);
"""


def frame_key(frame):
    attr = QUALIFIER.get(frame.FrameID)
    return f"{frame.FrameID}:{getattr(frame, attr)}" if attr else frame.FrameID


def trailer_keys(path):
    """The ID3v1 and APEv2 tags at the end of the file, as pseudo-keys."""
    found = []
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 160))
        tail = f.read()
    end = len(tail)
    if end >= 128 and tail[-128:-125] == b"TAG":
        found.append("ID3v1")
        end -= 128
    # The APE footer is the last 32 bytes of the APE tag, which sits before ID3v1.
    if end >= 32 and tail[end - 32:end - 24] == b"APETAGEX":
        found.append("APEv2")
    return found


def read(path):
    """Census one file: (size, mtime, version, error, {key: count})."""
    st = os.stat(path)
    keys = {}
    version = error = None
    try:
        # translate=False: the frames as stored, including v2.3-only ones a
        # v2.4 upgrade would silently drop.
        tags = ID3(path, translate=False, load_v1=False)
    except ID3NoHeaderError:
        tags = None
    except ID3Error as e:
        tags = None
        error = str(e) or type(e).__name__
    if tags is not None:
        version = ".".join(map(str, tags.version))
        for frame in tags.values():
            k = frame_key(frame)
            keys[k] = keys.get(k, 0) + 1
        for raw in tags.unknown_frames:
            k = "UNKNOWN:" + raw[:4].decode("latin-1")
            keys[k] = keys.get(k, 0) + 1
    for k in trailer_keys(path):
        keys[k] = 1
    return st.st_size, st.st_mtime_ns, version, error, keys


def try_read(path):
    try:
        return read(path), None
    except Exception as e:
        return None, e


def beets_keys():
    """The ID3 keys mediafile maps to a field, for exact match and as a
    lower-cased (frame, qualifier) set for the case-blind desc match it uses."""
    from mediafile import MediaField, MediaFile

    exact, desc = set(), set()
    for cls in MediaFile.__mro__:
        for field in vars(cls).values():
            if not isinstance(field, MediaField):
                continue
            for style in getattr(field, "_styles", ()):
                if not type(style).__name__.startswith("MP3"):
                    continue
                if hasattr(style, "description"):
                    desc.add((style.key, style.description.lower()))
                else:
                    exact.add(style.key)   # UFID's key already carries the owner
    exact.add("APIC")   # cover art: the images field, which has no _styles
    return exact, desc


def is_beets(key, exact, desc):
    frame, _, qual = key.partition(":")
    frame = V23_ALIASES.get(frame, frame) if not qual else frame
    return frame in exact or key in exact or (frame, qual.lower()) in desc


def connect(db):
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


def store(conn, key_ids, path, result):
    size, mtime, version, error, keys = result
    conn.execute("DELETE FROM files WHERE path = ?", (path,))
    file_id = conn.execute(
        "INSERT INTO files (path, size, mtime, version, error) VALUES (?, ?, ?, ?, ?)",
        (path, size, mtime, version, error)).lastrowid
    for k, n in keys.items():
        if k not in key_ids:
            conn.execute("INSERT OR IGNORE INTO keys (key) VALUES (?)", (k,))
            key_ids[k] = conn.execute("SELECT id FROM keys WHERE key = ?", (k,)).fetchone()[0]
        conn.execute("INSERT INTO file_keys (file_id, key_id, n) VALUES (?, ?, ?)",
                     (file_id, key_ids[k], n))


def scan(args):
    if not args.root.is_dir():
        sys.exit(f"Not a directory: {args.root}")
    conn = connect(args.db)
    known = {p: (s, m) for p, s, m in conn.execute("SELECT path, size, mtime FROM files")}
    key_ids = dict(conn.execute("SELECT key, id FROM keys"))

    paths = []
    for dirpath, _, names in os.walk(args.root):
        for name in names:
            if name.lower().endswith(".mp3"):
                paths.append(os.path.join(dirpath, name))
    paths.sort()

    if args.refresh:
        seen = set(paths)
        gone = [p for p in known if p not in seen]
        conn.executemany("DELETE FROM files WHERE path = ?", ((p,) for p in gone))
        conn.commit()
        todo = []
        for p in paths:
            if p in known:
                try:
                    st = os.stat(p)
                except OSError:
                    todo.append(p)
                    continue
                if (st.st_size, st.st_mtime_ns) == known[p]:
                    continue
            todo.append(p)
        print(f"{len(gone)} vanished files dropped", file=sys.stderr)
    else:
        todo = [p for p in paths if p not in known]
    print(f"{len(paths)} MP3s found, {len(paths) - len(todo)} already recorded, "
          f"{len(todo)} to read", file=sys.stderr)

    done = errors = unreadable = 0
    pool = ThreadPoolExecutor(max_workers=args.workers)
    try:
        for path, (result, err) in zip(todo, pool.map(try_read, todo)):
            if err is not None:
                errors += 1
                print(f"ERROR: {path}: {err}", file=sys.stderr)
                continue
            if result[3]:
                unreadable += 1
            store(conn, key_ids, path, result)
            done += 1
            if done % 5000 == 0:
                conn.commit()
                print(f"{done}/{len(todo)}", file=sys.stderr)
    finally:
        # Keep what was read: an interrupted run resumes from here.
        conn.commit()
        pool.shutdown(cancel_futures=True)
        conn.close()

    print(f"\n{done} recorded, {unreadable} with an unreadable ID3 tag, {errors} errors")
    sys.exit(1 if errors else 0)


def report(args):
    if not Path(args.db).is_file():
        sys.exit(f"No such census: {args.db}")
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)

    if args.key is not None:
        rows = conn.execute(
            "SELECT f.path, fk.n FROM files f JOIN file_keys fk ON fk.file_id = f.id "
            "JOIN keys k ON k.id = fk.key_id WHERE k.key = ? ORDER BY f.path"
            + (" LIMIT ?" if args.limit else ""),
            (args.key, args.limit) if args.limit else (args.key,))
        for path, n in rows:
            print(path if n == 1 else f"{path}\t({n} frames)")
        return

    total, no_tag, bad = conn.execute(
        "SELECT COUNT(*), SUM(version IS NULL AND error IS NULL), SUM(error IS NOT NULL) "
        "FROM files").fetchone()
    print(f"{total} files: {no_tag or 0} with no ID3v2 tag, {bad or 0} unreadable")
    for version, n in conn.execute(
            "SELECT version, COUNT(*) FROM files WHERE version IS NOT NULL "
            "GROUP BY version ORDER BY version"):
        print(f"  ID3v{version}: {n}")

    exact, desc = beets_keys()
    # Count off the key_id index alone and join files only for each key's
    # example: joining every file_keys row (tens of millions on a full
    # collection) to files is a random read per row.
    rows = conn.execute(
        "SELECT k.key, c.n, f.path FROM "
        "(SELECT key_id, COUNT(*) AS n, MIN(file_id) AS first FROM file_keys GROUP BY key_id) c "
        "JOIN keys k ON k.id = c.key_id JOIN files f ON f.id = c.first").fetchall()
    rows = [(is_beets(key, exact, desc), key, n, sample) for key, n, sample in rows]
    rows.sort(key=lambda r: (r[0], -r[2], r[1]))
    width = max((len(r[1]) for r in rows), default=3)
    print()
    print(f"{'owner':6}  {'files':>9}  {'key':{width}}  example")
    for owned, key, n, sample in rows:
        if owned and not args.all:
            continue
        print(f"{'beets' if owned else 'EXTRA':6}  {n:>9}  {key:{width}}  {sample}")
    hidden = sum(r[0] for r in rows)
    if hidden and not args.all:
        print(f"\n({hidden} keys beets writes not shown; --all lists them)")


def positive_int(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {n}")
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="read the tags of every MP3 under ROOT into DB")
    s.add_argument("root", type=Path)
    s.add_argument("db")
    s.add_argument("-w", "--workers", type=positive_int, default=16,
                   help="files to read in parallel (default: %(default)s)")
    s.add_argument("--refresh", action="store_true",
                   help="re-read changed files and drop vanished ones")
    r = sub.add_parser("report", help="summarise the census in DB")
    r.add_argument("db")
    r.add_argument("--all", action="store_true", help="include the keys beets writes")
    r.add_argument("--key", help="list the files carrying this key")
    r.add_argument("--limit", type=positive_int, help="with --key, stop after N files")
    args = ap.parse_args()
    (scan if args.cmd == "scan" else report)(args)


if __name__ == "__main__":
    main()
