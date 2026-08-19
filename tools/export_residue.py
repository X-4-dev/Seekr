"""
export_residue.py — B1 / R8: save the operator state a rebuild would destroy,
and put it back afterwards.

A Phase-B rebuild wipes `artists` and `albums` and re-imports from file tags.
Everything derivable from the audio comes back. Four things do not, because
nothing in the files records them — they are the operator's own decisions:

    artists with no owned albums   monitored, but nothing on disk to re-import
                                   them FROM. A rebuild simply loses these.
    wanted albums                  an intent about a release we do not own
    monitor_mode                   per-artist, where it is not the default
    priority                       the manual Wanted-queue rank

**Artist ids do not survive a rebuild**, so every key here is a cross-source
identifier (mb_id / deezer_id / discogs_id), with normalized_name as the last
resort. An export keyed on `artists.id` would be worthless at exactly the
moment it is needed, which is the whole difficulty of this tool.

Usage:

    # before the wipe
    python -m tools.export_residue --db /db/seekr.db --out residue.json

    # after the rebuild: dry run first (default), then write
    python -m tools.export_residue --db /db/seekr.db --apply residue.json
    python -m tools.export_residue --db /db/seekr.db --apply residue.json --write

`--apply` never creates an artist. A row that owns nothing cannot be
re-derived from files, and inventing it here would guess the identity this
project exists to stop guessing — so those are *reported* for the operator to
re-add through `POST /artists`, which syncs them properly.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Optional

from db import Database

SCHEMA_VERSION = 1
DEFAULT_MONITOR_MODE = "all"


def _artist_key(row: dict) -> dict:
    """The stable identity of an artist row, id deliberately excluded."""
    return {
        "mb_id": row.get("mb_id"),
        "deezer_id": row.get("deezer_id"),
        "discogs_id": row.get("discogs_id"),
        "normalized_name": row.get("normalized_name"),
        "name": row.get("name"),
    }


def _resolve(db: Database, key: dict) -> Optional[dict]:
    """Find the current row for an exported key. Cross-refs first, name last."""
    try:
        row = db.find_artist_by_any_cross_ref(
            mb_id=key.get("mb_id") or None,
            deezer_id=key.get("deezer_id"),
            discogs_id=key.get("discogs_id"),
        )
    except ValueError:
        # Different cross-refs point at different rows. That is R20/A9's
        # territory and not something this tool may silently pick a side in.
        return None
    if row:
        return row
    norm = key.get("normalized_name")
    if norm:
        rows = db.artists_by_normalized_name(norm)
        # Only when it is unambiguous: two rows sharing a name is exactly the
        # case where guessing would put the operator's intent on the wrong one.
        if len(rows) == 1:
            return rows[0]
    return None


def build_residue(db: Database) -> dict:
    """Read every piece of operator state a rebuild cannot re-derive."""
    with db._ro() as conn:                                  # noqa: SLF001
        artists = [dict(r) for r in conn.execute(
            "SELECT id, name, normalized_name, source, source_artist_id,"
            "       mb_id, deezer_id, discogs_id, monitor_mode, priority"
            "  FROM artists")]
        owned_artist_ids = {r[0] for r in conn.execute(
            "SELECT DISTINCT artist_id FROM albums WHERE owned = 1")}
        wanted = [dict(r) for r in conn.execute(
            "SELECT al.artist_id, al.title, al.normalized_title, al.year,"
            "       al.mb_release_group_id, al.deezer_album_id,"
            "       al.discogs_master_id"
            "  FROM albums al WHERE al.wanted = 1")]

    by_id = {a["id"]: a for a in artists}

    without_owned = []
    for a in artists:
        if a["id"] in owned_artist_ids:
            continue
        rec = _artist_key(a)
        rec.update({
            "source": a["source"],
            "source_artist_id": a["source_artist_id"],
            "monitor_mode": a["monitor_mode"],
            "priority": a["priority"],
        })
        without_owned.append(rec)

    monitor_modes = [
        {"artist": _artist_key(a), "monitor_mode": a["monitor_mode"]}
        for a in artists
        if (a["monitor_mode"] or DEFAULT_MONITOR_MODE) != DEFAULT_MONITOR_MODE
    ]

    ranked = sorted((a for a in artists if a["priority"] is not None),
                    key=lambda a: a["priority"])
    priorities = [{"artist": _artist_key(a), "priority": a["priority"]}
                  for a in ranked]

    wanted_albums = []
    for w in wanted:
        owner = by_id.get(w["artist_id"])
        if owner is None:
            continue
        wanted_albums.append({
            "artist": _artist_key(owner),
            "title": w["title"],
            "normalized_title": w["normalized_title"],
            "year": w["year"],
            "mb_release_group_id": w["mb_release_group_id"],
            "deezer_album_id": w["deezer_album_id"],
            "discogs_master_id": w["discogs_master_id"],
        })

    payload = {
        "schema_version": SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "artists_without_owned": without_owned,
        "monitor_modes": monitor_modes,
        "priorities": priorities,
        "wanted_albums": wanted_albums,
    }
    payload["counts"] = {k: len(payload[k]) for k in (
        "artists_without_owned", "monitor_modes", "priorities",
        "wanted_albums")}
    return payload


def _match_album(db: Database, artist_id: int, want: dict) -> Optional[dict]:
    """Find the rebuilt album row for an exported wanted album.

    Release identifiers first; title+year only as a fallback, and only within
    the one artist, so a title collision cannot cross artists.
    """
    albums = db.get_albums_for_artist(artist_id)
    for field in ("mb_release_group_id", "deezer_album_id",
                  "discogs_master_id"):
        needle = want.get(field)
        if not needle:
            continue
        for a in albums:
            if a.get(field) and a[field] == needle:
                return a
    norm = want.get("normalized_title")
    if norm:
        hits = [a for a in albums if a.get("normalized_title") == norm
                and (want.get("year") in (None, a.get("year")))]
        if len(hits) == 1:
            return hits[0]
    return None


def apply_residue(db: Database, residue: dict, *, write: bool = False) -> dict:
    """Re-apply an exported residue to a rebuilt DB. Dry run unless `write`.

    Never creates an artist -- see the module docstring.
    """
    report: dict = {}

    missing = []
    for rec in residue.get("artists_without_owned", []):
        if _resolve(db, rec) is None:
            missing.append(rec)
    report["artists_without_owned"] = {
        "total": len(residue.get("artists_without_owned", [])),
        "missing": missing,
    }

    applied = 0
    unresolved = []
    for m in residue.get("monitor_modes", []):
        row = _resolve(db, m["artist"])
        if row is None:
            unresolved.append(m["artist"])
            continue
        applied += 1
        if write:
            db.set_monitor_mode(row["id"], m["monitor_mode"])
    report["monitor_modes"] = {"applied": applied, "unresolved": unresolved}

    ordered_ids = []
    unresolved = []
    for p in residue.get("priorities", []):
        row = _resolve(db, p["artist"])
        if row is None:
            unresolved.append(p["artist"])
            continue
        ordered_ids.append(row["id"])
    if write and ordered_ids:
        # Densely re-ranks in the exported order, which is what
        # reorder_wanted_artists means; the absolute numbers are not restored
        # and do not need to be -- only the order is operator intent.
        db.reorder_wanted_artists(ordered_ids)
    report["priorities"] = {"applied": len(ordered_ids),
                            "unresolved": unresolved}

    applied = 0
    unresolved = []
    for w in residue.get("wanted_albums", []):
        row = _resolve(db, w["artist"])
        if row is None:
            unresolved.append({"artist": w["artist"], "title": w["title"]})
            continue
        album = _match_album(db, row["id"], w)
        if album is None:
            unresolved.append({"artist": w["artist"], "title": w["title"]})
            continue
        applied += 1
        if write:
            db.set_album_wanted(album["id"], True)
    report["wanted_albums"] = {"applied": applied, "unresolved": unresolved}
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.export_residue")
    ap.add_argument("--db", required=True, help="path to seekr.db")
    ap.add_argument("--out", help="write the residue export to this path")
    ap.add_argument("--apply", metavar="PATH",
                    help="re-apply a residue export to the DB")
    ap.add_argument("--write", action="store_true",
                    help="with --apply: actually write (default is a dry run)")
    args = ap.parse_args(argv)

    if bool(args.out) == bool(args.apply):
        ap.error("pass exactly one of --out (export) or --apply (restore)")

    db = Database(args.db)
    try:
        if args.out:
            residue = build_residue(db)
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(residue, f, indent=2, ensure_ascii=False)
            print(f"residue written to {args.out}")
            for k, v in residue["counts"].items():
                print(f"  {v:>6}  {k}")
            return 0

        with open(args.apply, encoding="utf-8") as f:
            residue = json.load(f)
        if residue.get("schema_version") != SCHEMA_VERSION:
            print(f"refusing: schema_version "
                  f"{residue.get('schema_version')!r} != {SCHEMA_VERSION}",
                  file=sys.stderr)
            return 1
        report = apply_residue(db, residue, write=args.write)
        print("DRY RUN — nothing written (pass --write)" if not args.write
              else "APPLIED")
        for section, data in report.items():
            if section == "artists_without_owned":
                print(f"  {section}: {data['total']} exported, "
                      f"{len(data['missing'])} MISSING from this DB")
                for m in data["missing"]:
                    print(f"      re-add: {m.get('name')!r} "
                          f"({m.get('source')} {m.get('source_artist_id')})")
                continue
            print(f"  {section}: {data['applied']} applied, "
                  f"{len(data['unresolved'])} unresolved")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
