#!/usr/bin/env python3
"""B2′'s apply half: act on the adjudicated overturn work list.

`probe_b2prime_report.py` produced the work list — per artist+column, the id
the row holds and the id its own files' evidence names. Adjudication split it
with the owned-link signal. **Nothing has ever acted on it**: the report is
read-only by construction, and the identity ladder cannot reach a row the
library already holds (C122/C131), so the 1,592 overturns have sat unresolved.

This applies them. Per row it does two things and refuses to do either
halfway:

1. **Retract the catalogue that arrived under the refuted id** —
   `db.retract_provenance`, which was built for exactly this and had no
   caller. It deletes an album only when the refuted id is its SOLE surviving
   non-quarantined provenance AND it is not owned, because 23% of album rows
   carry ids from two or more sources and the naive query would take out
   albums still legitimately in a proved source's catalogue.
2. **Swap the id** — `db.replace_artist_cross_ref`, a compare-and-swap that
   refuses if the column has moved since the work list was computed, or if
   another artist row already claims the target.

## Why it runs INSIDE the container

The report ran host-side against read-only *snapshots*. This one writes, and
the live DB lives in the container: opening `/db/seekr.db` from the host
unlinks the `-wal`/`-shm` and makes the file unreadable to every other
process until restart, which has already produced two false "production bug"
reports on this project. So it is copied in and run against the shipped code:

    docker cp tools/apply_b2prime.py seekr:/tmp/
    docker cp db.py                  seekr:/tmp/
    docker cp import-diagnostics/b2prime-overturns-adjudicated.tsv seekr:/tmp/
    docker exec seekr python /tmp/apply_b2prime.py \\
        --work-list /tmp/b2prime-overturns-adjudicated.tsv \\
        --journal /data/b2prime-apply.jsonl

That is a dry run. It writes nothing and prints what it WOULD do. Add
`--apply` to commit.

**`db.py` must be copied in too, and this was verified by running it, not by
reasoning about it.** The tool needs two things a deployed image predating it
does not have, and against the real container it failed with a bare
`KeyError: 'deleted_album_ids'` two hundred lines into the run. It never
overwrites `/app/db.py` -- the copy only goes ahead of it on `sys.path` -- and
it refuses to start if the db.py it found is too old.

## What it will not decide for you

**The signal's absolute precision is not measured.** C124's 57.0%/74.9% are
the SHARE of overturns the signal calls wrong (341/598 and 343/458), not a
validated hit rate for `id_is_wrong`. What is measured is the enrichment: the
signal fires on 0.75%/0.90% of agreements, so 76×/83×. That is strong
evidence it is informative and no evidence about how often it is right. The
default selection is `id_is_wrong` alone for that reason, and the journal
exists so a bad batch is recoverable without a restore.

`mb_id`'s 532 overturns carry signal `n/a` — MusicBrainz is its own control
and adjudicating them with it would be circular — so they are skipped by
default and `--signal` will not silently include them.

## The origin it writes, and why it is not `proved`

The work list records the id the ladder proved but NOT the grade of that
verdict: `reprove_existing_artist`'s report carries the HELD column's origin,
and `_origin_for(verdict)` was never called on the report path. So this tool
cannot tell a `proved`-grade verdict from a `provisional`-grade one, and
stamping `proved` would claim evidence it does not have.

It writes **`supplied`** — "the caller asserted this id as fact" — which is
literally what an operator applying an adjudicated work list is doing. It
sits in `artistresolve.VERIFIED_ORIGINS`, so the ladder will not re-guess the
column later. Override with `--origin` if a future run can carry the grade.

## Undo

Every applied row appends one JSON object carrying the old id, the old
origin, and the FULL `albums` row plus `album_provenance` rows of everything
deleted. `--undo <journal>` reverses it: ids and origins go back, deleted
album rows and their provenance are re-inserted.

Tracks are NOT restored — they cascade on delete and a sync re-fetches them.
Everything a user could have set by hand (`wanted`, `monitored`,
`monitor_override`) IS restored, because that is intent and a re-sync would
not bring it back.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from typing import Iterable, Optional

# Artist names carry characters cp1252 cannot encode (a non-breaking hyphen
# killed the first run three rows in). The container is UTF-8, but this tool
# is driven from a Windows host during dry runs and a crash in the REPORTING
# path would be a spectacularly silly way to lose a batch.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover - non-TTY streams
        pass

# The app's modules, then -- AHEAD of them -- whatever sits beside this file.
# Order matters, and getting it wrong is how this first shipped: with the app
# directory at position 0, a db.py copied in next to the tool is shadowed by
# the deployed one, and PYTHONPATH cannot override it either.
#
# The tool needs `retract_provenance` to return `deleted_album_ids`, and needs
# `replace_artist_cross_ref` to exist at all. A deployed image predating them
# has NEITHER, so the tool travels with its own db.py rather than demanding an
# image rebuild -- the way B2's report avoided needing a deploy (C123).
# Everything db.py itself imports still resolves from /app, which is right:
# the image is built from this branch, so only db.py is behind.
sys.path.insert(0, os.environ.get("SEEKR_APP_DIR", "/app"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from db import Database  # noqa: E402

if not hasattr(Database, "replace_artist_cross_ref"):
    # Fail here rather than 200 rows into a KeyError on `deleted_album_ids`,
    # which is what the too-old db.py actually produces.
    raise SystemExit(
        "the db.py on sys.path predates this tool (no "
        "replace_artist_cross_ref). Copy this branch's db.py in beside "
        "apply_b2prime.py -- `docker cp db.py seekr:/tmp/` -- and re-run. "
        "Do NOT overwrite /app/db.py."
    )

# The work list names a cross-ref COLUMN; retraction is keyed by SOURCE.
# album_provenance.source_artist_id holds the source's artist id as text.
_COLUMN_SOURCE = {
    "mb_id": "musicbrainz",
    "deezer_id": "deezer",
    "discogs_id": "discogs",
}

# Lower is better, matching SourceRegistry's SOURCE_PRIORITY shape.
# retract_provenance needs it to recompute a surviving album's source label,
# and it must be supplied because priority is user-configured at runtime.
_DEFAULT_PRIORITIES = {"musicbrainz": 0, "deezer": 1, "discogs": 2}

# `n/a` is mb_id, which no signal can judge without circularity. It is not in
# the default set and --signal takes an explicit list, so including it is
# always a deliberate act.
_DEFAULT_SIGNALS = ("id_is_wrong",)

_ALBUM_COLUMNS = (
    "id", "artist_id", "title", "normalized_title", "year", "thumb",
    "release_type", "source", "source_priority", "owned", "monitored",
    "monitor_override", "added_at", "tracks_synced_at", "discogs_master_id",
    "mb_release_group_id", "deezer_album_id", "wanted", "updated_at", "path",
    "discogs_release_id",
)


def load_work_list(path: str, signals: Iterable[str]) -> list[dict]:
    """Rows of the adjudicated TSV whose signal is in `signals`.

    The file's leading `#` lines are prose, not a header — csv.DictReader
    would otherwise take the first comment as the field names.
    """
    wanted = set(signals)
    with open(path, encoding="utf-8") as fh:
        body = (line for line in fh if not line.startswith("#"))
        rows = [r for r in csv.DictReader(body, delimiter="\t")]
    out = []
    for r in rows:
        if r.get("signal") not in wanted:
            continue
        if r.get("column") not in _COLUMN_SOURCE:
            continue
        if not r.get("held") or not r.get("proved"):
            continue
        if str(r["held"]) == str(r["proved"]):
            continue
        r["artist_id"] = int(r["artist_id"])
        out.append(r)
    return out


def _snapshot_albums(db: Database, album_ids: list[int]) -> tuple[list, list]:
    """The full album rows and their provenance, for the journal.

    Taken BEFORE the delete: afterwards the rows are gone and an undo would
    have nothing to re-insert.
    """
    if not album_ids:
        return [], []
    conn = db._connect()
    ph = ",".join("?" * len(album_ids))
    albums = [dict(r) for r in conn.execute(
        f"SELECT {', '.join(_ALBUM_COLUMNS)} FROM albums WHERE id IN ({ph})",
        album_ids)]
    prov = [dict(r) for r in conn.execute(
        f"SELECT album_id, source, source_artist_id, origin, quarantined, "
        f"first_seen FROM album_provenance WHERE album_id IN ({ph})",
        album_ids)]
    return albums, prov


def plan_row(db: Database, row: dict) -> dict:
    """Decide what would happen to one work-list row, writing nothing.

    Every refusal names itself. An apply run that silently did nothing for a
    third of its input would be indistinguishable from one that worked.
    """
    artist = db.get_artist(row["artist_id"])
    if artist is None:
        return {"action": "skip", "reason": "artist_gone"}
    # The work list was computed against a snapshot; a merge, a split or the
    # empty-artist sweep can move an id out from under it, so the name is
    # checked as well as the id.
    if artist["name"] != row["name"]:
        return {"action": "skip", "reason": "name_moved",
                "detail": f"{row['name']!r} -> {artist['name']!r}"}
    column = row["column"]
    held_now = artist[column]
    if held_now is None or str(held_now) != str(row["held"]):
        return {"action": "skip", "reason": "held_moved",
                "detail": f"{row['held']!r} -> {held_now!r}"}
    claimed = db.find_artist_by_any_cross_ref(**{column: row["proved"]})
    if claimed is not None and claimed["id"] != artist["id"]:
        # C125's collaboration-credit cluster lands here: several rows whose
        # owned albums are all one act's releases prove that act's id. This
        # is the guard that keeps them from colliding, and it is expected to
        # fire, not an anomaly.
        return {"action": "skip", "reason": "target_claimed",
                "detail": f"artist {claimed['id']} ({claimed['name']!r})"}
    return {"action": "apply"}


def apply_row(db: Database, row: dict, *, priorities: dict, origin: str,
              dry_run: bool) -> dict:
    """Retract the refuted catalogue, then swap the id. In that order.

    Order matters: retraction is keyed on the id being refuted, so swapping
    first would leave the catalogue keyed to an id the row no longer holds
    and nothing would ever find it again.
    """
    plan = plan_row(db, row)
    if plan["action"] != "apply":
        return {**row, **plan}

    column = row["column"]
    source = _COLUMN_SOURCE[column]

    # Dry-run first even on a real run: it is the only way to learn WHICH
    # albums are doomed while they still exist to be snapshotted.
    preview = db.retract_provenance(
        source, row["held"], priorities=priorities, dry_run=True)
    doomed = preview["deleted_album_ids"]

    entry = {
        "artist_id": row["artist_id"],
        "name": row["name"],
        "column": column,
        "source": source,
        "old_id": str(row["held"]),
        "new_id": str(row["proved"]),
        "new_origin": origin,
        "albums_deleted": preview["albums_deleted"],
        "albums_kept": preview["albums_kept"],
        "provenance_rows_removed": preview["provenance_rows_removed"],
    }

    if dry_run:
        return {**entry, "action": "would_apply"}

    albums, prov = _snapshot_albums(db, doomed)
    # The KEPT albums need snapshotting too, and missing this made the first
    # real undo come back 17 provenance rows short. A kept album is not
    # untouched: retract_provenance strips the refuted attestation from it,
    # NULLs that source's cross-ref column, and recomputes source and
    # source_priority from what survives. Undoing the deletions alone leaves
    # those albums in their post-retraction state for ever.
    kept_albums, kept_prov = _snapshot_albums(db, preview["kept_album_ids"])
    result = db.retract_provenance(
        source, row["held"], priorities=priorities, dry_run=False)

    # If the real delete took a different set than the preview, the snapshot
    # is not a complete undo record and the journal must say so rather than
    # imply a reversal it cannot perform.
    drifted = sorted(set(result["deleted_album_ids"]) - {a["id"] for a in albums})

    swap = db.replace_artist_cross_ref(
        row["artist_id"], column, row["proved"],
        origin=origin, expected_current=row["held"])

    entry.update({
        "action": "applied" if swap["ok"] else "retracted_only",
        "swap_ok": swap["ok"],
        "swap_reason": swap["reason"],
        "old_origin": swap["old_origin"],
        "albums_deleted": result["albums_deleted"],
        "albums_kept": result["albums_kept"],
        "provenance_rows_removed": result["provenance_rows_removed"],
        "deleted_albums": albums,
        "deleted_provenance": prov,
        "kept_albums": kept_albums,
        "kept_provenance": kept_prov,
    })
    if drifted:
        entry["undo_incomplete"] = drifted
    return entry


def undo(db: Database, journal_path: str, *, dry_run: bool) -> dict:
    """Reverse an applied run, newest entry first.

    Newest first because two entries can touch one artist (352 of the 1,205
    have more than one column overturned), and reversing them in write order
    would restore the older state and then overwrite it with the newer one.
    """
    entries = []
    with open(journal_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    entries = [e for e in entries if e.get("action") in
               ("applied", "retracted_only")]

    stats = {"ids_restored": 0, "albums_restored": 0, "provenance_restored": 0,
             "kept_albums_restored": 0, "refused": []}
    for entry in reversed(entries):
        if dry_run:
            stats["ids_restored"] += 1 if entry.get("swap_ok") else 0
            stats["albums_restored"] += len(entry.get("deleted_albums", []))
            stats["provenance_restored"] += (
                len(entry.get("deleted_provenance", []))
                + len(entry.get("kept_provenance", [])))
            stats["kept_albums_restored"] += len(entry.get("kept_albums", []))
            continue

        if entry.get("swap_ok"):
            back = db.replace_artist_cross_ref(
                entry["artist_id"], entry["column"], entry["old_id"],
                origin=entry.get("old_origin"),
                expected_current=entry["new_id"])
            if back["ok"]:
                stats["ids_restored"] += 1
            else:
                stats["refused"].append(
                    {"artist_id": entry["artist_id"],
                     "column": entry["column"], "reason": back["reason"]})

        albums = entry.get("deleted_albums", [])
        prov = entry.get("deleted_provenance", []) + entry.get(
            "kept_provenance", [])
        kept = entry.get("kept_albums", [])
        if albums or prov or kept:
            conn = db._connect()
            with conn:
                for a in albums:
                    cols = ", ".join(a.keys())
                    ph = ", ".join("?" * len(a))
                    conn.execute(
                        f"INSERT OR IGNORE INTO albums ({cols}) VALUES ({ph})",
                        list(a.values()))
                    stats["albums_restored"] += 1
                for pr in prov:
                    cols = ", ".join(pr.keys())
                    ph = ", ".join("?" * len(pr))
                    conn.execute(
                        f"INSERT OR IGNORE INTO album_provenance ({cols}) "
                        f"VALUES ({ph})", list(pr.values()))
                    stats["provenance_restored"] += 1
                # Only the columns retract_provenance actually mutates are
                # put back, rather than the whole snapshotted row: anything
                # else about these albums may legitimately have changed since
                # the run, and an undo has no business reverting that.
                mutated = ("source", "source_priority") + tuple(
                    db._SOURCE_ALBUM_ID_COLUMNS.get(entry["source"], ()))
                for a in kept:
                    assigns = ", ".join(f"{c} = ?" for c in mutated)
                    conn.execute(
                        f"UPDATE albums SET {assigns} WHERE id = ?",
                        (*(a[c] for c in mutated), a["id"]))
                    stats["kept_albums_restored"] += 1
    return stats


def source_priorities(db: Database) -> dict:
    """SOURCE_PRIORITY as this instance has it configured.

    `retract_provenance` recomputes a surviving album's `source` label from
    this mapping, so reading it from anywhere but the live setting would
    relabel albums by a preference the operator did not choose. Parsed the
    same way `SourceRegistry.__init__` parses it — lower index is better —
    rather than by building a registry, which would want API tokens and three
    HTTP clients to answer a question the settings table already answers.
    """
    try:
        import settings
        raw = settings.resolve_typed(db, "SOURCE_PRIORITY")
    except Exception as exc:  # noqa: BLE001 - a tool, not a service
        print(f"note: using default source priorities ({exc})", file=sys.stderr)
        return dict(_DEFAULT_PRIORITIES)
    # SOURCE_PRIORITY is declared KIND_LIST, so resolve_typed hands back a
    # LIST, not the comma string the env var carries. Calling str() on it and
    # splitting produced keys like "['discogs'" — a mapping that ranked every
    # real source below a nonexistent one, which would have relabelled every
    # surviving album's `source` from the wrong preference order. Accept both
    # shapes rather than trusting one.
    if isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        parts = str(raw).split(",")
    names = [str(n).strip().lower() for n in parts if str(n).strip()]
    if not names:
        return dict(_DEFAULT_PRIORITIES)
    priorities = {name: idx for idx, name in enumerate(names)}
    # A source missing from the setting still has provenance rows, and
    # retract_provenance's CASE would rank it 99 either way; naming it
    # explicitly keeps the mapping total and the ranking readable.
    for name in _DEFAULT_PRIORITIES:
        priorities.setdefault(name, len(priorities))
    return priorities


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--work-list", required=False,
                   help="b2prime-overturns-adjudicated.tsv")
    p.add_argument("--db", default=os.environ.get("SEEKR_DB_PATH", "/db/seekr.db"))
    p.add_argument("--journal", default="/data/b2prime-apply.jsonl")
    p.add_argument("--signal", action="append", default=None,
                   help=f"signal values to act on (default: "
                        f"{', '.join(_DEFAULT_SIGNALS)})")
    p.add_argument("--origin", default="supplied",
                   help="origin stamped on the replacement id")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--offset", type=int, default=0,
                   help="skip the first N work-list rows, so a run can "
                        "continue where a --limit batch stopped")
    p.add_argument("--apply", action="store_true",
                   help="actually write; without it nothing is changed")
    p.add_argument("--undo", metavar="JOURNAL",
                   help="reverse a previous run from its journal")
    args = p.parse_args(argv)

    db = Database(args.db)

    if args.undo:
        stats = undo(db, args.undo, dry_run=not args.apply)
        verb = "would restore" if not args.apply else "restored"
        print(f"{verb}: {stats['ids_restored']} ids, "
              f"{stats['albums_restored']} albums, "
              f"{stats['provenance_restored']} provenance rows, "
              f"{stats['kept_albums_restored']} kept album(s) relabelled back")
        for r in stats["refused"]:
            print(f"  REFUSED artist {r['artist_id']} {r['column']}: {r['reason']}")
        return 0

    if not args.work_list:
        p.error("--work-list is required unless --undo is given")

    signals = tuple(args.signal) if args.signal else _DEFAULT_SIGNALS
    rows = load_work_list(args.work_list, signals)
    # Offset before limit: the pair has to name the same window on every run,
    # and the work list's order is stable because it is read from the file.
    total = len(rows)
    if args.offset:
        rows = rows[args.offset:]
    if args.limit:
        rows = rows[:args.limit]
    priorities = source_priorities(db)

    print(f"work list: {len(rows)} of {total} row(s) with signal in "
          f"{signals}" + (f", from offset {args.offset}" if args.offset else ""))
    print(f"mode: {'APPLY (writing)' if args.apply else 'dry run (no writes)'}")
    print(f"source priorities: {priorities}")

    counts: dict[str, int] = {}
    albums_deleted = 0
    journal = None
    if args.apply:
        journal = open(args.journal, "a", encoding="utf-8")

    try:
        for i, row in enumerate(rows, 1):
            entry = apply_row(db, row, priorities=priorities,
                              origin=args.origin, dry_run=not args.apply)
            action = entry.get("action", "?")
            counts[action] = counts.get(action, 0) + 1
            if action in ("would_apply", "applied", "retracted_only"):
                albums_deleted += entry.get("albums_deleted", 0)
            # Skips are journalled as well: the console scrolls past, and a
            # run that refused 128 of 684 rows must be able to say WHICH.
            # undo() filters on action, so these are inert to it.
            if journal is not None:
                journal.write(json.dumps(entry) + "\n")
                journal.flush()
            if action == "skip":
                print(f"  [{i}/{len(rows)}] SKIP {row['name']} "
                      f"{row['column']}: {entry['reason']}"
                      f"{' — ' + entry['detail'] if entry.get('detail') else ''}")
            else:
                print(f"  [{i}/{len(rows)}] {action.upper()} {row['name']} "
                      f"{row['column']} {entry['old_id']} -> {entry['new_id']} "
                      f"({entry['albums_deleted']} album(s) deleted, "
                      f"{entry['albums_kept']} kept)")
    finally:
        if journal is not None:
            journal.close()

    print()
    print("summary:")
    for action, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {action:16} {n}")
    print(f"  albums deleted   {albums_deleted}")
    if args.apply:
        print(f"  journal          {args.journal}")
    else:
        print("  nothing was written — add --apply to commit")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
