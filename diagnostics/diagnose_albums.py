"""
diagnose_albums.py — Phase 0 diagnostic for the multi-source merge plan.

Two subcommands:

  survey
      Run SQL-only queries against the local seekr DB to find artists where
      the multi-source merge appears to have failed: every album row has NULL
      on a cross-source ID column despite the artist row having the
      corresponding source ID set.

  artist <artist_id>
      For one artist, fetch albums directly from MusicBrainz and Discogs via
      the same source clients sync.py uses, then compare the result against
      what's currently in the albums table. Reveals whether the source pull
      actually returned the album, and whether duplicate-title rows are
      hiding the merge.

DB path resolves the same way main.py does: SEEKR_DB_PATH env, falling back
to ./seekr.db. The `artist` subcommand additionally needs DISCOGS_TOKEN /
MB_TOKEN / USER_AGENT etc. in the environment — same vars sync.py reads.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Optional

# This script lives in diagnostics/ but imports seekr's top-level modules.
# Put the repo root (this file's parent directory) on sys.path so those
# imports resolve when the script is launched directly from any directory.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import Database
from matching import normalize_title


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
    return Database(path)


# ---------------------------------------------------------------------------
# survey — SQL only, no source-client calls
# ---------------------------------------------------------------------------


_SURVEY_QUERIES = {
    "mb": (
        "mb_release_group_id",
        "mb_id",
    ),
    "discogs": (
        "discogs_master_id",
        "discogs_id",
    ),
    "deezer": (
        "deezer_album_id",
        "deezer_id",
    ),
}


def cmd_survey(_args: argparse.Namespace) -> int:
    db = _db()
    conn = db._connect()

    print("=" * 72)
    print("Phase 0 survey: per-source cross-ID coverage on album rows")
    print("=" * 72)

    # Overall ID-column coverage on the albums table.
    print("\n[1] Overall album-row ID coverage")
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN mb_release_group_id IS NOT NULL THEN 1 ELSE 0 END) AS with_mb,
            SUM(CASE WHEN discogs_master_id   IS NOT NULL THEN 1 ELSE 0 END) AS with_discogs,
            SUM(CASE WHEN deezer_album_id     IS NOT NULL THEN 1 ELSE 0 END) AS with_deezer
        FROM albums
        """
    ).fetchone()
    total = row["total"] or 0
    print(f"    total albums:               {total}")
    if total:
        for label, key in (
            ("with mb_release_group_id", "with_mb"),
            ("with discogs_master_id",   "with_discogs"),
            ("with deezer_album_id",     "with_deezer"),
        ):
            n = row[key] or 0
            pct = (100.0 * n / total) if total else 0.0
            print(f"    {label:30s} {n:>7d}  ({pct:5.1f}%)")

    # Per-artist "every album NULL for ID X despite the artist having that source's ID"
    for source_label, (album_col, artist_col) in _SURVEY_QUERIES.items():
        print(
            f"\n[2.{source_label}] Artists with {artist_col} set but every "
            f"album row has NULL {album_col}"
        )
        rows = conn.execute(
            f"""
            SELECT a.id, a.name, a.{artist_col} AS source_id,
                   COUNT(al.id) AS album_count
            FROM artists a
            JOIN albums  al ON al.artist_id = a.id
            WHERE a.{artist_col} IS NOT NULL
            GROUP BY a.id
            HAVING SUM(CASE WHEN al.{album_col} IS NOT NULL THEN 1 ELSE 0 END) = 0
               AND COUNT(al.id) > 0
            ORDER BY album_count DESC
            """
        ).fetchall()
        print(f"    {len(rows)} artist(s) match")
        for r in rows[:10]:
            print(
                f"      artist_id={r['id']:>5d}  albums={r['album_count']:>4d}  "
                f"{artist_col}={r['source_id']}  name={r['name']!r}"
            )
        if len(rows) > 10:
            print(f"      ... and {len(rows) - 10} more")

    # Duplicate-rows-per-album signal: same artist, distinct rows that share
    # any cross-source ID (would indicate the title-keyed conflict path
    # missed but ID-based dedup should have caught them).
    print(
        "\n[3] Within-artist duplicate album rows sharing a cross-source ID "
        "(possible title-divergence duplicates that the merge logic should "
        "have collapsed)"
    )
    for col in ("mb_release_group_id", "discogs_master_id", "deezer_album_id"):
        dups = conn.execute(
            f"""
            SELECT artist_id, {col} AS sid, COUNT(*) AS n,
                   GROUP_CONCAT(title, ' || ') AS titles
            FROM albums
            WHERE {col} IS NOT NULL
            GROUP BY artist_id, {col}
            HAVING n > 1
            ORDER BY n DESC
            LIMIT 5
            """
        ).fetchall()
        print(f"    by {col}: {len(dups)} cluster(s)")
        for d in dups:
            print(
                f"      artist_id={d['artist_id']:>5d}  {col}={d['sid']}  "
                f"n={d['n']}  titles={d['titles']!r}"
            )

    return 0


# ---------------------------------------------------------------------------
# artist — pull MB/Discogs live and diff against DB
# ---------------------------------------------------------------------------


def cmd_artist(args: argparse.Namespace) -> int:
    from sync import build_sources_from_env, _collect_musicbrainz, _collect_discogs

    db = _db()
    artist = db.get_artist(args.artist_id)
    if not artist:
        print(f"error: no artist with id={args.artist_id}", file=sys.stderr)
        return 2

    print("=" * 72)
    print(f"Artist {artist['id']}: {artist['name']!r}")
    print(f"  source={artist.get('source')}  "
          f"mb_id={artist.get('mb_id')}  "
          f"discogs_id={artist.get('discogs_id')}  "
          f"deezer_id={artist.get('deezer_id')}")
    print(f"  synced_at={artist.get('synced_at')}")
    print("=" * 72)

    # ----- DB side -----
    db_rows = db.get_albums_for_artist(args.artist_id)
    db_by_norm: dict[str, list[dict]] = {}
    for r in db_rows:
        db_by_norm.setdefault(r["normalized_title"], []).append(r)
    print(f"\n[DB] {len(db_rows)} album row(s) under this artist")
    null_mb = sum(1 for r in db_rows if r["mb_release_group_id"] is None)
    null_dg = sum(1 for r in db_rows if r["discogs_master_id"]   is None)
    null_dz = sum(1 for r in db_rows if r["deezer_album_id"]     is None)
    print(f"     NULL mb_release_group_id: {null_mb}/{len(db_rows)}")
    print(f"     NULL discogs_master_id:   {null_dg}/{len(db_rows)}")
    print(f"     NULL deezer_album_id:     {null_dz}/{len(db_rows)}")
    if db_rows:
        print("     first 5 rows:")
        for r in db_rows[:5]:
            print(
                f"       id={r['id']:>5d} "
                f"src={r['source']:<11s} "
                f"prio={r['source_priority']} "
                f"mb={r['mb_release_group_id']} "
                f"dg={r['discogs_master_id']} "
                f"dz={r['deezer_album_id']}  "
                f"title={r['title']!r}"
            )

    # ----- live source pulls -----
    sources = build_sources_from_env()
    try:
        if artist.get("mb_id"):
            print(f"\n[MB] fetching release-groups for mb_id={artist['mb_id']} ...")
            try:
                mb_records = _collect_musicbrainz(sources, artist["mb_id"])
            except Exception as exc:
                print(f"     MB pull raised: {exc!r}")
                mb_records = []
            print(f"     MB returned {len(mb_records)} record(s)")
            _diff_against_db("MB", mb_records, db_by_norm)
        else:
            print("\n[MB] skipped: artist has no mb_id")

        if artist.get("discogs_id"):
            print(f"\n[Discogs] fetching masters for discogs_id={artist['discogs_id']} ...")
            try:
                dg_records = _collect_discogs(sources, artist["discogs_id"])
            except Exception as exc:
                print(f"     Discogs pull raised: {exc!r}")
                dg_records = []
            print(f"     Discogs returned {len(dg_records)} record(s)")
            _diff_against_db("Discogs", dg_records, db_by_norm)
        else:
            print("\n[Discogs] skipped: artist has no discogs_id")
    finally:
        sources.close()

    if args.title:
        needle = normalize_title(args.title)
        print(f"\n[focus] searching for normalized title {needle!r}")
        hits = [r for r in db_rows if r["normalized_title"] == needle]
        print(f"     {len(hits)} DB row(s) match exactly")
        for r in hits:
            print(f"       id={r['id']} title={r['title']!r}")
        near = [
            r for r in db_rows
            if needle in r["normalized_title"] or r["normalized_title"] in needle
        ]
        print(f"     {len(near)} DB row(s) match by substring")
        for r in near:
            print(f"       id={r['id']} norm={r['normalized_title']!r}")

    return 0


def _diff_against_db(
    label: str,
    records: list[dict],
    db_by_norm: dict[str, list[dict]],
) -> None:
    """Compare source records against DB rows keyed by normalized_title."""
    if not records:
        return

    id_cols = ("mb_release_group_id", "discogs_master_id", "deezer_album_id")

    not_in_db: list[dict] = []
    # (record, db_row, mismatched_col, source_value) — the DB row matched by
    # title but does not carry the id this source returned for it.
    id_disagrees: list[tuple[dict, dict, str, object]] = []
    matched = 0
    for rec in records:
        norm = normalize_title(rec["title"])
        db_rows = db_by_norm.get(norm) or []
        if not db_rows:
            not_in_db.append(rec)
            continue
        matched += 1
        # Did the merge propagate this source's ID into the DB row?
        for src_col in id_cols:
            src_val = rec.get(src_col)
            if src_val is None:
                continue
            if all(r.get(src_col) != src_val for r in db_rows):
                id_disagrees.append((rec, db_rows[0], src_col, src_val))
                break

    # Source-side normalized-title collisions: two distinct release groups /
    # masters / albums whose titles normalize to the same string. The DB
    # enforces UNIQUE(artist_id, normalized_title), so these collapse into ONE
    # row that can hold only a single id — the other(s) then surface in
    # id_disagrees with the DB row carrying the *twin's* id (not NULL). This is
    # the usual, benign cause of an "id disagrees" hit; a NULL db value is the
    # one to actually worry about.
    src_by_norm: dict[str, list[dict]] = {}
    for rec in records:
        src_by_norm.setdefault(normalize_title(rec["title"]), []).append(rec)
    collisions = {k: v for k, v in src_by_norm.items() if len(v) > 1}

    print(f"     [{label}] matched by normalized_title:   {matched}/{len(records)}")
    print(f"     [{label}] in source but NOT in DB:       {len(not_in_db)}")
    for rec in not_in_db[:5]:
        ids = ", ".join(f"{k}={rec[k]}" for k in id_cols if rec.get(k) is not None)
        print(f"       title={rec['title']!r}  year={rec.get('year')}  {ids}")
    if len(not_in_db) > 5:
        print(f"       ... and {len(not_in_db) - 5} more")

    print(
        f"     [{label}] in DB but the DB row's id disagrees (NULL or mismatch): "
        f"{len(id_disagrees)}"
    )
    for rec, db_row, col, src_val in id_disagrees[:5]:
        print(
            f"       title={rec['title']!r}  {col}: source={src_val} "
            f"db_row={db_row.get(col)!r}  "
            f"(db_row.id={db_row['id']} db_src={db_row['source']!r})"
        )
    if len(id_disagrees) > 5:
        print(f"       ... and {len(id_disagrees) - 5} more")

    print(
        f"     [{label}] source records colliding on normalized_title: "
        f"{len(collisions)}"
    )
    for norm, recs in list(collisions.items())[:5]:
        print(f"       norm={norm!r} ({len(recs)} records):")
        for rec in recs:
            sid = next((f"{k}={rec[k]}" for k in id_cols if rec.get(k)), "(no id)")
            print(f"         title={rec['title']!r}  {sid}")
    if len(collisions) > 5:
        print(f"       ... and {len(collisions) - 5} more")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def cmd_mb_probe(args: argparse.Namespace) -> int:
    """Hit MB's /release-group endpoint directly and print the raw response.

    Bypasses _collect_musicbrainz and list_albums to surface 4xx/5xx, empty
    200s, proxy-filter behaviour, and any deserialisation issues that
    list_albums would swallow.
    """
    import requests
    from sources.musicbrainz import API_BASE

    # The historical malformed filter that caused the 2026-05 incident:
    # MB's browse endpoint treats this pipe-delimited list as one literal
    # type name and returns release-group-count:0. The constant was removed
    # from sources/musicbrainz.py with the fix, but the probe keeps a local
    # copy so `mb-probe` (without --no-type-filter) can still reproduce the
    # broken request on demand and confirm MB still chokes on it.
    _MB_TYPE_FILTER = (
        "album|single|ep|compilation|live|soundtrack|remix|demo|"
        "mixtape/street|dj-mix"
    )

    mb_id = args.mb_id
    user_agent = os.environ.get(
        "MB_USER_AGENT",
        os.environ.get("USER_AGENT", "seekr/2.0 ( seekr@example.com )"),
    )
    token = os.environ.get("MB_TOKEN", "").strip()
    proxy_url = os.environ.get("PROXY_URL", "").strip() or None

    headers = {
        "User-Agent": user_agent,
        "Accept": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    params = {
        "artist": mb_id,
        "limit": 100,
        "offset": 0,
        "fmt": "json",
    }
    if not args.no_type_filter:
        params["type"] = _MB_TYPE_FILTER
    url = f"{API_BASE}/release-group"

    print("=" * 72)
    print(f"MB probe: GET {url}")
    print(f"  artist (mb_id) = {mb_id}")
    print(f"  User-Agent     = {user_agent!r}")
    print(f"  Authorization  = {'Bearer ***' if token else '(none)'}")
    print(f"  proxy          = {proxy_url or '(none)'}")
    print("=" * 72)

    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    try:
        resp = requests.get(
            url, params=params, headers=headers,
            proxies=proxies, timeout=(10, 30),
        )
    except Exception as exc:
        print(f"\nrequest raised: {exc!r}")
        return 1

    print(f"\nstatus: {resp.status_code}")
    print(f"final URL: {resp.url}")
    print("response headers (selected):")
    for h in ("content-type", "content-length", "server", "x-ratelimit-remaining", "x-ratelimit-limit", "x-mb-api"):
        v = resp.headers.get(h)
        if v is not None:
            print(f"  {h}: {v}")

    body = resp.text
    print(f"\nbody length: {len(body)}")
    print("body preview (first 800 chars):")
    print(body[:800])

    try:
        data = resp.json()
    except Exception:
        print("\n(body is not valid JSON)")
        return 0

    if isinstance(data, dict):
        print("\nparsed JSON structure:")
        print(f"  release-group-count: {data.get('release-group-count')}")
        groups = data.get("release-groups") or []
        print(f"  release-groups (got): {len(groups)}")
        for rg in groups[:3]:
            print(
                f"    - id={rg.get('id')}  title={rg.get('title')!r}  "
                f"primary={rg.get('primary-type')}  "
                f"first-release={rg.get('first-release-date')}"
            )
        if not groups and data.get("error"):
            print(f"  error: {data.get('error')!r}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[1] if __doc__ else "")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("survey", help="SQL-only coverage survey across all artists")

    pa = sub.add_parser("artist", help="Compare live source pulls vs DB for one artist")
    pa.add_argument("artist_id", type=int)
    pa.add_argument(
        "--title", default=None,
        help="optional album title to focus on (compares its normalized form "
             "against the artist's DB rows)",
    )

    pm = sub.add_parser(
        "mb-probe",
        help="Raw MB /release-group GET — prints status, headers, body. "
             "Reveals why list_albums returns empty.",
    )
    pm.add_argument("mb_id", help="MusicBrainz artist UUID")
    pm.add_argument(
        "--no-type-filter", action="store_true",
        help="drop the type= param (probe sends the historical malformed "
             "filter by default to reproduce the 2026-05 bug)",
    )

    args = p.parse_args(argv)
    if args.cmd == "survey":
        return cmd_survey(args)
    if args.cmd == "artist":
        return cmd_artist(args)
    if args.cmd == "mb-probe":
        return cmd_mb_probe(args)
    p.error(f"unknown command: {args.cmd}")  # exits


if __name__ == "__main__":
    sys.exit(main())