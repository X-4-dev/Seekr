"""
dedupe_albums.py — one-time cleanup of cross-source duplicate albums.

The multi-source upsert dedups albums only on an exact normalized-title match,
so the same release spelled differently by two sources ("Splitting The Atom" vs
"Splitting The Atom EP") survives as two rows. This script finds every such
pair whose tracklists are *identical* and whose titles match the shared
six-tier matcher, then merges each cluster into one canonical album — recording
the merged-away titles as aliases so a future sync won't re-create them.

Usage:

    python -m tools.dedupe_albums            # dry run: print every plan
    python -m tools.dedupe_albums --apply     # perform the merges
    python -m tools.dedupe_albums --artist 42 # scope to one artist

Dry run is the default and touches nothing. Review its output, then re-run with
--apply. The merge logic is db.Database.dedupe_artist — identical to the
post-sync hook — so this script and live sync can never disagree on what counts
as a duplicate.

DB path resolves like main.py: SEEKR_DB_PATH env, falling back to ./seekr.db
(in Docker the DB is /data/seekr.db inside the container). Back up the DB before
--apply if you want a safety net; merges are irreversible.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

# This script lives in tools/ but imports seekr's top-level modules.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import Database


def _db() -> Database:
    path = os.environ.get("SEEKR_DB_PATH", "seekr.db")
    if not os.path.exists(path):
        print(f"error: DB not found at {path}", file=sys.stderr)
        print(
            "hint: set SEEKR_DB_PATH to point at your seekr.db "
            "(in Docker that's usually /data/seekr.db inside the container)",
            file=sys.stderr,
        )
        sys.exit(2)
    db = Database(path)
    db.init()  # ensure the album_aliases table (m015) exists
    return db


def _artist_ids(db: Database, only: int | None) -> list[int]:
    if only is not None:
        return [only]
    with db._ro() as conn:
        return [
            r[0] for r in conn.execute(
                "SELECT id FROM artists ORDER BY id"
            ).fetchall()
        ]


def _print_plan(artist_id: int, plan: dict) -> None:
    s = plan["survivor"]
    print(
        f"  artist {artist_id}: keep [{s['id']}] {s['title']!r} "
        f"({s['source']}, {plan['tracks']} tracks)"
    )
    for v in plan["victims"]:
        print(f"      merge [{v['id']}] {v['title']!r} ({v['source']})")


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(
        description="Merge cross-source duplicate albums with identical "
                    "tracklists. Dry run by default.",
    )
    ap.add_argument(
        "--apply", action="store_true",
        help="perform the merges (default is a dry run that changes nothing)",
    )
    ap.add_argument(
        "--artist", type=int, default=None, metavar="ID",
        help="restrict to a single artist id",
    )
    ap.add_argument(
        "--quiet", action="store_true",
        help="print only the final summary, not each merge plan",
    )
    args = ap.parse_args(argv)

    db = _db()
    artist_ids = _artist_ids(db, args.artist)

    total_groups = 0
    total_removed = 0
    artists_touched = 0
    started = time.time()

    for i, artist_id in enumerate(artist_ids, start=1):
        plans = db.dedupe_artist(artist_id, dry_run=not args.apply)
        if plans:
            artists_touched += 1
            total_groups += len(plans)
            total_removed += sum(len(p["victims"]) for p in plans)
            if not args.quiet:
                for plan in plans:
                    _print_plan(artist_id, plan)
        if i % 1000 == 0:
            print(
                f"... scanned {i}/{len(artist_ids)} artists "
                f"({total_removed} duplicates found so far)",
                file=sys.stderr,
            )

    verb = "merged" if args.apply else "would merge"
    print(
        f"\n{'APPLIED' if args.apply else 'DRY RUN'}: "
        f"{verb} {total_removed} duplicate album(s) in {total_groups} "
        f"cluster(s) across {artists_touched} artist(s) "
        f"in {time.time() - started:.1f}s."
    )
    if not args.apply and total_removed:
        print("Re-run with --apply to perform these merges.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
