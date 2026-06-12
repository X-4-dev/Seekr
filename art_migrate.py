"""
art_migrate.py - one-off recompression and pruning pass over the art cache.

The cache originally stored source images byte-for-byte, which meant
full-resolution Discogs scans and 1000x1000 Deezer XLs backing a UI that
never renders anything larger than 116px — ~20GB at 15k-artist scale.
Ingest now recompresses (art_cache.recompress); this script applies the
same treatment to everything cached before that existed, and can prune
files whose source URL no longer appears anywhere in the database (meta
refreshes swap image URLs and removed artists leave files behind; nothing
else ever deletes from the cache).

Each file's size class comes from which DB column its URL hash matches:
artist thumb/image -> ARTIST_MAX_EDGE, album thumbs and Cover Art Archive
URLs -> COVER_MAX_EDGE. CAA URLs are registered for every album with a
release-group id — even those that since gained a source thumb — so prune
errs toward keeping.

Run inside the container (the image ships this file; SEEKR_DB_PATH is set):

    docker exec <container> python art_migrate.py             # recompress
    docker exec <container> python art_migrate.py --dry-run   # survey only
    docker exec <container> python art_migrate.py --prune     # + orphans

Safe while the server is up: the DB is opened read-only, and rewrites use
the same tmp-file + os.replace dance as the cache itself, so a concurrent
reader always sees a complete file under one extension or the other.
Re-runnable: output WebP files fit their size class by construction, so a
second pass skips them.
"""

from __future__ import annotations

import argparse
import io
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Union

from PIL import Image

import art_cache
from art_cache import (
    ARTIST_MAX_EDGE,
    COVER_MAX_EDGE,
    KNOWN_EXTS,
    ArtCache,
    caa_release_group_url,
)

PROGRESS_EVERY = 5000


def build_expected(db_path: str) -> dict[str, int]:
    """Map cache key -> size class for every URL the current DB could
    serve. Anything on disk outside this map is an orphan."""
    expected: dict[str, int] = {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for thumb, image in conn.execute("SELECT thumb, image FROM artists"):
            for url in (thumb, image):
                if url:
                    expected[ArtCache._key(url)] = ARTIST_MAX_EDGE
        rows = conn.execute("SELECT thumb, mb_release_group_id FROM albums")
        for thumb, rgid in rows:
            if thumb:
                expected[ArtCache._key(thumb)] = COVER_MAX_EDGE
            if rgid:
                expected[ArtCache._key(caa_release_group_url(rgid))] = COVER_MAX_EDGE
    finally:
        conn.close()
    return expected


@dataclass
class Stats:
    recompressed: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    skipped: int = 0          # already WebP within its size class
    unprocessable: int = 0    # wouldn't decode / animated; left as-is
    orphans: int = 0
    orphan_bytes: int = 0
    orphans_deleted: int = 0
    markers: int = 0          # .miss files for still-valid URLs
    stale: int = 0            # leftover .tmp-* / unknown names
    errors: list[str] = field(default_factory=list)


def _fits(body: bytes, max_edge: int) -> bool:
    try:
        with Image.open(io.BytesIO(body)) as img:
            return img.width <= max_edge and img.height <= max_edge
    except Exception:
        return False


# Worker result: (kind, bytes_before, bytes_after) or an error string.
_Result = Union[tuple[str, int, int], str]


def _process(path: Path, max_edge: int, dry_run: bool) -> _Result:
    try:
        body = path.read_bytes()
        if path.suffix == ".webp" and _fits(body, max_edge):
            return ("skipped", len(body), len(body))
        packed = art_cache.recompress(body, max_edge)
        if packed is None:
            return ("unprocessable", len(body), len(body))
        new_body, _ = packed
        if not dry_run:
            # Same atomic dance as ArtCache.fetch; the tmp name's fake
            # extension keeps it out of KNOWN_EXTS so a crashed run's
            # leftovers are swept as stale by the next pass.
            final = path.with_suffix(".webp")
            tmp = path.with_name(
                f"{path.stem}.tmp-migrate-{os.getpid()}-{threading.get_ident()}"
            )
            tmp.write_bytes(new_body)
            os.replace(tmp, final)
            if path != final:
                path.unlink(missing_ok=True)
        return ("recompressed", len(body), len(new_body))
    except OSError as exc:
        return f"{path.name}: {exc}"


def run(db_path: str, root: Path, *, prune: bool = False, dry_run: bool = False,
        workers: int = 4) -> Stats:
    expected = build_expected(db_path)
    stats = Stats()
    todo: list[tuple[Path, int]] = []

    for path in sorted(root.iterdir()):
        if not path.is_file():
            continue
        key, _, ext = path.name.partition(".")
        if ext == "miss":
            if key in expected:
                stats.markers += 1
            else:
                stats.orphans += 1
                if prune and not dry_run:
                    path.unlink(missing_ok=True)
                    stats.orphans_deleted += 1
            continue
        if ext not in KNOWN_EXTS:
            # Crash leftovers (.tmp-*) and anything else we never wrote —
            # but a young tmp file may be a live download mid-write, so
            # only sweep ones old enough to be certainly dead.
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                continue
            if age > 3600:
                stats.stale += 1
                if not dry_run:
                    path.unlink(missing_ok=True)
            continue
        max_edge = expected.get(key)
        if max_edge is None:
            stats.orphans += 1
            stats.orphan_bytes += path.stat().st_size
            if prune and not dry_run:
                path.unlink(missing_ok=True)
                stats.orphans_deleted += 1
            continue
        todo.append((path, max_edge))

    done = 0
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = pool.map(
            lambda item: _process(item[0], item[1], dry_run), todo
        )
        for result in results:
            done += 1
            if isinstance(result, str):
                stats.errors.append(result)
            else:
                kind, before, after = result
                if kind == "skipped":
                    stats.skipped += 1
                elif kind == "unprocessable":
                    stats.unprocessable += 1
                else:
                    stats.recompressed += 1
                    stats.bytes_before += before
                    stats.bytes_after += after
            if done % PROGRESS_EVERY == 0:
                rate = done / max(time.monotonic() - started, 1e-9)
                print(f"  ... {done}/{len(todo)} files ({rate:.0f}/s)",
                      flush=True)
    return stats


def _fmt(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Recompress the art cache to UI display sizes; "
                    "optionally prune files no DB row references.")
    parser.add_argument("--db", default=os.environ.get("SEEKR_DB_PATH", "seekr.db"),
                        help="SQLite database path (default: $SEEKR_DB_PATH)")
    parser.add_argument("--prune", action="store_true",
                        help="delete orphaned files (no matching DB URL)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would change without writing")
    parser.add_argument("--workers", type=int, default=4,
                        help="parallel recompression threads (default: 4)")
    args = parser.parse_args(argv)

    if not Path(args.db).exists():
        print(f"database not found: {args.db}", file=sys.stderr)
        return 1
    root = art_cache.cache_dir_for(SimpleNamespace(path=args.db))
    if not root.is_dir():
        print(f"art cache directory not found: {root}", file=sys.stderr)
        return 1

    mode = "DRY RUN — no files will be touched" if args.dry_run else \
        ("recompress + prune" if args.prune else "recompress only")
    print(f"art cache: {root}\ndatabase:  {args.db}\nmode:      {mode}")

    stats = run(args.db, root, prune=args.prune, dry_run=args.dry_run,
                workers=args.workers)

    saved = stats.bytes_before - stats.bytes_after
    verb = "would recompress" if args.dry_run else "recompressed"
    print(f"\n{verb}: {stats.recompressed} files, "
          f"{_fmt(stats.bytes_before)} -> {_fmt(stats.bytes_after)} "
          f"(saves {_fmt(saved)})")
    print(f"already at size: {stats.skipped}")
    if stats.unprocessable:
        print(f"left as-is (undecodable/animated): {stats.unprocessable}")
    if stats.stale:
        verb = "would remove" if args.dry_run else "removed"
        print(f"stale tmp/unknown files — {verb}: {stats.stale}")
    print(f"negative markers kept: {stats.markers}")
    if stats.orphans:
        if args.prune:
            verb = "would delete" if args.dry_run else "deleted"
            note = f"{verb} ({_fmt(stats.orphan_bytes)})"
        else:
            note = (f"holding {_fmt(stats.orphan_bytes)} — "
                    f"rerun with --prune to delete")
        print(f"orphans (no DB row references them): {stats.orphans} — {note}")
    for err in stats.errors:
        print(f"error: {err}", file=sys.stderr)
    return 1 if stats.errors else 0


if __name__ == "__main__":
    sys.exit(main())
