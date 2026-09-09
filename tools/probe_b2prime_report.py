#!/usr/bin/env python3
"""B2′'s report: what does the evidence say about the ids the old path guessed?

`sync.reprove_existing_artist` skips any column whose origin is not
`provisional`, so the GUESSED ids -- the contaminated population this project
exists for -- were the one bucket A8 never re-examined. With
`report_name_origin=True, report_only=True` it re-proves them against a
reference set and reports, per column, `{column, origin, held, proved,
agrees}`, writing nothing.

This runs the SHIPPED function. A second copy of the decision would measure
the copy (matching.py is this project's standing example), and the point is
to know what the code that ships concludes.

## Why this is a tool and not a feature

The report needs a reference set, which only the file tags can supply, and
the server has no tag reading (C45). That is why it was originally built to
ride `POST /artists` -- but neither bulk CLI path re-POSTs an artist it finds
already monitored, so the branch it lives on is never entered (C122), and
wiring one up means a report-only mode on a write path plus a rebuild of both
images to run a measurement once. beets already wrote the tags into its own
database, so the whole thing collapses into one host-side pass.

## What it can and cannot say

- **It cannot examine an artist that owns nothing.** No owned files, no
  reference set. 10,293 of 18,252 rows own two or more albums with a path;
  the rest are outside this instrument's reach and the report says so.
- **A refusal is not an overturn.** `prove_identity` returning REFUSED means
  the sources did not corroborate anything, and counting that against the
  held id would let a refusal rate masquerade as a contamination rate.
  Refusals are counted in their own column.
- **An overturn is a work-list entry, not a verdict.** C81 measured them
  wrong 64% (Deezer) / 80% (Discogs) of the time -- high precision, not
  certainty. Hand-check before acting, and run the positive control: if
  MusicBrainz's id does not overlap the reference either, the titles cannot
  discriminate and the case proves nothing (it fired on 5 of 25 last time).
- **The reference set is bound by PATH, not by name.** Binding by name would
  hand each row the tags of whichever artist shares its name, reproducing the
  error being measured. P0.6 measured the path binding at 99.8% correct;
  the residual 0.2% is a floor under any false-overturn rate here.

## Running it

    ./.venv/Scripts/python.exe tools/probe_b2prime_report.py --limit 300 \\
        --workers 15 --proxy-url http://100.64.10.14:3128

Read-only on both databases. Appends JSONL and resumes, so an interrupted run
costs only what it had not measured. `--report-only` re-renders from the
JSONL without spending a request.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

# The shipped LEAD rule. It lived in the `seekr` CLI until that was retired;
# it is now in collectionscan, which is where the scan applies it.
import collectionscan  # noqa: E402

# Imported at module level for its reference-set helpers.
# `_force_utf8_stdout` is NOT called by the import, which is the property that
# keeps it safe to import from a test module (see that function's docstring).
from tools import probe_verdict_distribution as _verdict_probe  # noqa: E402

COLUMNS = ("mb_id", "deezer_id", "discogs_id")
DEFAULT_SEEKR_DB = "beets-diagnostics/seekr.db"
DEFAULT_BEETS_DB = "beets-diagnostics/beets.db"
DEFAULT_OUT = "import-diagnostics/b2prime-report.jsonl"

#: Used to tell a track file from an album directory when folding a path to
#: its key. Deliberately an extension list rather than "does it contain a
#: dot": 'Album Vol. 2' and 'B.E.P' are directories, and stripping either
#: would key the album on its PARENT -- binding a reference set to the wrong
#: artist, which is the one failure this join exists to avoid.
_AUDIO_SUFFIXES = (".mp3", ".flac", ".m4a", ".mp4", ".ogg", ".opus", ".wav",
                   ".aac", ".wma", ".alac", ".aiff", ".aif", ".ape", ".mpc",
                   ".wv", ".dsf", ".m4b")


def _force_utf8_stdout() -> None:
    """Re-wrap stdout as UTF-8 for the half of this library that is
    unprintable on a cp1252 console. Called from main(), NEVER at import:
    at import it replaces the interpreter's stdout for whatever else is in
    the process, which made 33 unrelated tests fail once."""
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                      errors="replace", line_buffering=True)


def _ro(path: str) -> sqlite3.Connection:
    """immutable=1 is the one form that touches no -wal/-shm sidecar.

    Opening a live /data/*.db from Windows unlinks them and makes the file
    unreadable to every other process until restart; it has produced two
    false "production bug" reports. These are snapshots and stay read-only.
    """
    conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# the LEAD rule, borrowed from the CLI rather than restated
# ---------------------------------------------------------------------------

#: `seekr._reference_set_for_lead`, bound once so a test can assert this is
#: the SHIPPED rule and not a second copy of it. matching.py is this project's
#: standing example of what a hand-copied rule costs, and
#: `diagnose_resolution.py` is the second: it lagged the CLI's matcher for
#: months without anyone noticing.
_LEAD_RULE = collectionscan._reference_set_for_lead


class _RowAsResolved:
    """A seekr artist row wearing `ResolvedArtist`'s four id attributes.

    `_artist_holds_tag_id` asks a row for every id it carries, because a tag
    MBID can resolve to a Discogs-anchored row and then the credit's id lives
    in `mb_id` while the anchor lives elsewhere. That is an attribute
    interface, and a sqlite3.Row is not one -- hence this adapter rather than
    a change to the shipped function.
    """

    __slots__ = ("source_artist_id", "mb_id", "discogs_id", "deezer_id")

    def __init__(self, row):
        def get(key):
            try:
                return row[key]
            except (IndexError, KeyError):
                return None
        self.source_artist_id = get("source_artist_id")
        self.mb_id = get("mb_id")
        self.discogs_id = get("discogs_id")
        self.deezer_id = get("deezer_id")


def narrow_to_lead(reference_set, row):
    """`reference_set` reduced to the releases THIS row actually leads.

    P0.6's rule as §5.7.7 states it: identity anchors on the credit's FIRST
    entry, so a release this row merely appears on is evidence about whoever
    leads it. Returns None when nothing survives -- the correct outcome, not a
    failure, because the files then say nothing about this row's own identity
    and A5 should refuse rather than prove somebody else.

    **This tool ran without it until 2026-08-12** (0 occurrences against the
    CLI's 3), which is why B2''s apply run wrote 11 ids belonging to another
    artist and had to be reverted (C141), and why non-lead reference sets
    account for 69.4% of all defended overturns (C145). A SINGLE-release
    artist is more exposed than the population that produced those figures,
    not less: if its one release is non-lead the set is 100% non-lead, with no
    second release to dilute it.
    """
    return _LEAD_RULE(reference_set, _RowAsResolved(row))


# ---------------------------------------------------------------------------
# selection
# ---------------------------------------------------------------------------

def guess_columns(row) -> list:
    """The columns of one artist row that hold a GUESS.

    Delegates to artistresolve so the tool and the shipped gate cannot
    disagree about what a guess is.
    """
    import artistresolve
    return [c for c in COLUMNS
            if row[c] is not None
            and artistresolve.is_guess_origin(row[f"{c}_origin"])]


def eligible_rows(seekr_db: str) -> list:
    """Artist rows holding at least one guess-origin id AND owning at least
    ONE album with a path.

    Without a guess there is nothing to examine, and that half is unchanged.

    **The second half was `>= 2` until 2026-08-12**, on the grounds that
    "without two owned albums there is no corroboration, so `prove_identity`
    can only ever return PROVISIONAL". That was true of the ladder as it stood
    and is no longer: 5.6 accepts one release plus a tracklist agreeing with
    ours, and `sync._stage3_lone_provisional` is now its call site. The old
    threshold excluded **7,869 of the 7,948** rows that sit outside every
    file-evidence instrument (C155) -- a population defined by what the ladder
    could do with the evidence, never by the evidence itself.

    A PROVISIONAL outcome is still a legitimate result and is still reported
    as one. What changed is that it is no longer the ONLY possible outcome.
    """
    conn = _ro(seekr_db)
    try:
        rows = conn.execute(f"""
            SELECT a.id, a.name, a.source_artist_id,
                   {', '.join(f'a.{c}, a.{c}_origin' for c in COLUMNS)}
              FROM artists a
             WHERE a.id IN (
                   SELECT artist_id FROM albums
                    WHERE owned = 1 AND path IS NOT NULL AND TRIM(path) <> ''
                    GROUP BY artist_id HAVING COUNT(*) >= 1)
             ORDER BY a.id
        """).fetchall()
        return [r for r in rows if guess_columns(r)]
    finally:
        conn.close()


def owned_paths(seekr_db: str) -> dict:
    """artist_id -> [album directory key], for every owned album with a path."""
    conn = _ro(seekr_db)
    try:
        out = defaultdict(list)
        for row in conn.execute(
                "SELECT artist_id, path FROM albums "
                "WHERE owned = 1 AND path IS NOT NULL AND TRIM(path) <> ''"):
            out[row["artist_id"]].append(dir_key(row["path"]))
        return out
    finally:
        conn.close()


def dir_key(path) -> str:
    """The album directory's last two components, lowercased.

    seekr stores 'Artist Dir/Album Dir (Year)' relative to the music root;
    beets stores that same directory plus a filename, as bytes, and possibly
    absolute. The last two components are what both spellings share.
    Undecodable bytes are a real thing in a real library and must cost one
    album, not the pass.
    """
    if isinstance(path, bytes):
        path = path.decode("utf-8", "surrogateescape")
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    if len(parts) > 2 and parts[-1].lower().endswith(_AUDIO_SUFFIXES):
        parts = parts[:-1]           # a track file, not the album directory
    return "/".join(parts[-2:]).lower()


def beets_albums_by_dir(beets_db: str) -> dict:
    """album directory key -> the beets album record.

    Reuses probe_stage2b_yield.albums_by_artist for the record shape (and
    its tracklist pass) rather than restating the query: the records carry
    their own beets album id, so they can simply be re-keyed. The directory
    comes from the items' paths, which is the only place beets records it.
    """
    from tools.probe_stage2b_yield import albums_by_artist

    by_id = {rec["id"]: rec
             for records in albums_by_artist(beets_db).values()
             for rec in records}
    conn = _ro(beets_db)
    try:
        out = {}
        for row in conn.execute(
                "SELECT album_id, path FROM items WHERE album_id IS NOT NULL"):
            record = by_id.get(row["album_id"])
            if record is not None:
                out.setdefault(dir_key(row["path"]), record)
        return out
    finally:
        conn.close()


def candidates(seekr_db: str, beets_db: str) -> list:
    """Every eligible artist, with the reference set its own files support."""
    from tools.probe_verdict_distribution import reference_set_for_albums  # noqa: F401

    paths = owned_paths(seekr_db)
    by_dir = beets_albums_by_dir(beets_db)
    out = []
    for row in eligible_rows(seekr_db):
        records, seen = [], set()
        for key in paths.get(row["id"], ()):
            record = by_dir.get(key)
            if record is not None and record["id"] not in seen:
                seen.add(record["id"])
                records.append(record)
        # ONE release is enough to be worth examining. Two is still what
        # stage 2 needs to PROVE on its own -- "one is not a smaller sample,
        # it is a different verdict" was the note here and it still holds for
        # stage 2 -- but 5.6's other arm accepts one release plus a tracklist
        # that agrees with ours, and stage 3 now runs on a lone provisional.
        # Zero releases remains the real floor: no files, no reference set.
        if len(records) < 1:
            continue
        # The set is narrowed to what this row LEADS before it is handed
        # on. Narrowing AFTER the <2 check above is deliberate: the check
        # counts the releases the files offer, and the rule then decides how
        # many of them are about this row. None means nothing survived, and
        # such a row is dropped rather than examined against another artist's
        # records.
        reference_set = narrow_to_lead(reference_set_for_albums(records[:8]), row)
        if reference_set is None:
            continue
        out.append({
            "artist": {"id": row["id"], "name": row["name"],
                       **{c: row[c] for c in COLUMNS},
                       **{f"{c}_origin": row[f"{c}_origin"] for c in COLUMNS}},
            "guess_columns": guess_columns(row),
            "reference_set": reference_set,
        })
    return out


# ---------------------------------------------------------------------------
# the measurement
# ---------------------------------------------------------------------------

class _NoDatabase:
    """Every attribute access raises.

    `report_only=True` reaches no database, and a stub that merely recorded
    calls would let a write pass in silence -- on the very columns this run
    exists to measure. This turns the property into an assertion the run
    makes once per artist.
    """

    def __getattr__(self, name):
        raise AssertionError(
            f"report-only reprove touched the database: db.{name}")


def measure_one(sources, sync, entry: dict) -> dict:
    """One artist through the shipped function. Never raises."""
    from matching import strip_disambiguation
    from sources import SourceUnavailable

    artist = entry["artist"]
    started = time.time()
    base = {"artist_id": artist["id"], "name": artist["name"],
            "releases": len(entry["reference_set"].get("releases") or []),
            "guess_columns": entry["guess_columns"]}
    try:
        report = sync.reprove_existing_artist(
            sources, _NoDatabase(), artist, entry["reference_set"],
            name=strip_disambiguation(artist["name"]),
            report_name_origin=True, report_only=True)
    except SourceUnavailable as exc:
        # An outage is not a refusal, and it is certainly not agreement.
        # Recorded as its own status so a flaky hour cannot quietly deflate
        # the overturn rate.
        return {**base, "status": "outage", "examined": [], "columns": [],
                "detail": f"{type(exc).__name__}: {exc}"[:200],
                "elapsed_s": round(time.time() - started, 2)}
    except Exception as exc:
        return {**base, "status": "error", "examined": [], "columns": [],
                "detail": f"{type(exc).__name__}: {exc}"[:200],
                "elapsed_s": round(time.time() - started, 2)}
    return {**base, "status": "reported",
            "examined": report["examined"],
            "columns": report["name_origin"],
            "elapsed_s": round(time.time() - started, 2)}


# ---------------------------------------------------------------------------
# tallies and rendering
# ---------------------------------------------------------------------------

def tally_columns(rows) -> dict:
    """Per column: examined, agrees, overturns, refused.

    `refused` is derived as examined-minus-reported rather than counted
    directly, because the shipped function reports nothing for a refusal --
    correctly, since a refusal is not an overturn.
    """
    tally = {c: {"examined": 0, "agrees": 0, "overturns": 0, "refused": 0}
             for c in COLUMNS}
    for row in rows:
        reported = set()
        for entry in row.get("columns") or ():
            reported.add(entry["column"])
            bucket = tally[entry["column"]]
            bucket["agrees" if entry["agrees"] else "overturns"] += 1
        for column in row.get("examined") or ():
            tally[column]["examined"] += 1
            if column not in reported:
                tally[column]["refused"] += 1
    return tally


def is_vacuous(rows) -> bool:
    """Did this run examine nothing at all?

    Trap 6.1 made mechanical: an empty report is indistinguishable from a
    clean one unless somebody already knows the filter matched nothing. The
    renderer refuses to print a clean-looking summary over a vacuous run.
    """
    return not any(row.get("examined") for row in rows)


def overturns(rows) -> list:
    out = []
    for row in rows:
        for entry in row.get("columns") or ():
            if not entry["agrees"]:
                out.append({"artist_id": row["artist_id"],
                            "name": row["name"], **entry})
    return out


def report(rows) -> None:
    statuses = defaultdict(int)
    for row in rows:
        statuses[row.get("status", "?")] += 1

    print(f"\nB2' report over {len(rows)} artist(s)")
    print("  " + "  ".join(f"{k}={v}" for k, v in sorted(statuses.items())))

    if is_vacuous(rows):
        print("\n  !! NOTHING WAS EXAMINED. This is not a clean result -- it")
        print("     is an instrument that reached no columns. Check the")
        print("     guess-origin filter and the path join before reading")
        print("     anything else here as a finding.")
        return

    tally = tally_columns(rows)
    print(f"\n{'column':<12} {'examined':>9} {'agrees':>8} {'OVERTURN':>9} "
          f"{'refused':>8} {'overturn%':>10}")
    for column in COLUMNS:
        t = tally[column]
        decided = t["agrees"] + t["overturns"]
        share = (100.0 * t["overturns"] / decided) if decided else 0.0
        print(f"{column:<12} {t['examined']:>9} {t['agrees']:>8} "
              f"{t['overturns']:>9} {t['refused']:>8} {share:>9.1f}%")
    print("  ^ overturn% is over columns that DECIDED (agrees + overturns).")
    print("    A refusal is the sources declining to answer, not evidence")
    print("    against the held id.")

    found = overturns(rows)
    print(f"\n{len(found)} overturn(s) -- the work list. First 20:")
    for entry in found[:20]:
        origin = entry["origin"] or "(null)"
        print(f"  ! {(entry['name'] or '')[:34]:<34} {entry['column']:<11} "
              f"held {entry['held']:<12} proved {entry['proved']:<12} "
              f"[{origin}]")

    if statuses.get("outage"):
        print(f"\nWARNING: {statuses['outage']} outage(s). An outage is not a")
        print("refusal; if the count is non-trivial, re-run rather than")
        print("quoting the rates above.")


def write_tsv(rows, path: Path) -> None:
    """The operator artifact: one line per overturn, sorted, greppable."""
    from datetime import datetime

    lines = [f"# B2' overturn work list — "
             f"{datetime.now().isoformat(timespec='seconds')}",
             "# held = the id the row holds today; proved = what its own "
             "files' evidence names",
             "\t".join(("artist_id", "name", "column", "origin", "held",
                        "proved"))]
    for entry in sorted(overturns(rows),
                        key=lambda e: (e["column"], e["name"] or "")):
        lines.append("\t".join(str(v).replace("\t", " ") for v in (
            entry["artist_id"], entry["name"], entry["column"],
            entry["origin"] or "", entry["held"], entry["proved"])))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# io
# ---------------------------------------------------------------------------

def read_rows(path: Path) -> list:
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def append_row(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def main() -> int:
    _force_utf8_stdout()
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--seekr-db", default=DEFAULT_SEEKR_DB)
    p.add_argument("--beets-db", default=DEFAULT_BEETS_DB)
    p.add_argument("--out", default=DEFAULT_OUT,
                   help="JSONL, appended and resumed")
    p.add_argument("--tsv", default=None,
                   help="write the overturn work list here")
    p.add_argument("--limit", type=int, default=0,
                   help="stop after N artists (0 = all). The pilot is 300.")
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--proxy-url", default="")
    p.add_argument("--report-only", action="store_true",
                   help="re-render from the JSONL; spends no request")
    args = p.parse_args()

    out_path = Path(args.out)
    if args.report_only:
        rows = read_rows(out_path)
        report(rows)
        if args.tsv:
            write_tsv(rows, Path(args.tsv))
        return 0

    _load_env(_REPO_ROOT / ".env")
    # Set BEFORE build_sources_from_env, which reads all three from the
    # environment. The host .env ships PROXY_URL empty, so without this the
    # registry builds one direct lane and --workers is a ban, not a speed-up.
    if args.proxy_url:
        os.environ["PROXY_URL"] = args.proxy_url
    if args.workers > 1:
        os.environ["RATE_LIMIT_PROFILE"] = "proxy"
        os.environ["PROXY_IP_COUNT"] = str(args.workers)

    from tools.probe_verdict_distribution import check_parallel_config
    check_parallel_config(args.workers, os.environ.get("PROXY_URL", ""))

    import sync
    from main import build_sources_from_env

    sources = build_sources_from_env({})
    done = {row["artist_id"] for row in read_rows(out_path)}
    todo = [e for e in candidates(args.seekr_db, args.beets_db)
            if e["artist"]["id"] not in done]
    if args.limit:
        todo = todo[:args.limit]

    print(f"{len(done)} already measured, {len(todo)} to go — "
          f"{args.workers} worker(s)\n")

    started, n = time.time(), 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(measure_one, sources, sync, e): e
                   for e in todo}
        for future in as_completed(futures):
            append_row(out_path, future.result())
            n += 1
            if n % 25 == 0 or n == len(todo):
                rate = n / max(time.time() - started, 1e-9)
                print(f"  [{n:>5}/{len(todo)}] {rate * 60:5.1f} artists/min")

    print(f"\n{n} artists in {(time.time() - started) / 60:.1f} min")
    rows = read_rows(out_path)
    report(rows)
    if args.tsv:
        write_tsv(rows, Path(args.tsv))
        print(f"\nwork list: {args.tsv}")
    print(f"raw: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
