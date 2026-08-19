#!/usr/bin/env python3
"""Spec §6.4 / C82 -- is there a SECOND global key for Discogs?

**The problem, exactly.** `_stage1b` is worth exactly one fact -- its key is
`urlrel:<mb_id>`, one per artist, and its own docstring says so -- while
`MIN_CORROBORATION` is 2. Discogs' only stage-1 global key is the barcode,
and this collection's barcodes are largely digital-distribution UPCs a
physical-media database never carried. So **5,257 rows (99.5% of Discogs'
provisional bucket) can never be proved however much catalogue they gain.**
More albums do not help; only a second INDEPENDENT key does.

## The candidate route this measures

    file tags -> MB RELEASE id -> MB /release?inc=url-rels -> discogs.com
              -> discogs.get_release(N) -> artist_id

Stage 1b asks MusicBrainz what an *artist* links to. This asks what one of
**our own releases** links to, and then reads the artist off Discogs' own
credit for that release. Nothing here is a name search (§0.5 rule 2).

**One fact is enough here, which is why this route is worth testing at all.**
Stage 1b already supplies one; a single release-level link makes two, and
71.7% of the stuck population owns exactly one release. A per-release key
therefore does not need a deep catalogue -- it needs one link to exist.

## The independence caveat, stated up front

Both facts come from MusicBrainz editors, so they are not independent the way
an ISRC and a barcode are. They are different ASSERTIONS with different
failure modes -- one about an artist, one about a release we can name from
our own tags, arriving via Discogs' own credit -- but a reader applying §0.5
rule 5 strictly should treat a promotion from this route as weaker than one
from two genuinely separate namespaces. That is a design ruling for the
operator, not something this probe can settle. What the probe settles is
whether the link EXISTS often enough for the question to matter.

## The control matters more than the headline

The stuck population is, by construction, the one whose releases are digital
distributions -- precisely what Discogs under-covers. A low hit rate there is
only meaningful against a hit rate on releases that DO carry a physical
barcode, which is what `--control` samples. Without it, "the route does not
work" and "this population has no physical releases" are indistinguishable,
and they call for opposite decisions.

    ./.venv/Scripts/python.exe tools/probe_discogs_second_key.py --n 80
    ./.venv/Scripts/python.exe tools/probe_discogs_second_key.py --report-only

Read-only on both databases. Appends and resumes.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import random
import sqlite3
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

UA = {"User-Agent": "seekr-identity-probe/1.0 ( you@example.com )"}
MB_PAUSE = 1.2          # MusicBrainz' 1 req/s floor, per exit IP
DISCOGS_PAUSE = 1.0

#: Releases to try per artist before giving up on it. Stage 1b already
#: supplies one fact, so ONE link is enough -- this is a cap on how hard the
#: probe looks, not on how many facts the route would use.
RELEASES_PER_ARTIST = 3


def mb_get(path, params=""):
    url = f"https://musicbrainz.org/ws/2/{path}?fmt=json{params}"
    for attempt in range(3):
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, headers=UA), timeout=25) as r:
                out = json.load(r)
            time.sleep(MB_PAUSE)
            return out
        except Exception as exc:                      # noqa: BLE001
            if attempt == 2:
                time.sleep(MB_PAUSE)
                return {"_err": f"{type(exc).__name__}: {exc}"}
            time.sleep(3.0)
    return {"_err": "unreachable"}


def discogs_ids_in(body):
    """Discogs release/master ids this MB release links to."""
    found = []
    for rel in body.get("relations") or []:
        res = ((rel.get("url") or {}).get("resource")) or ""
        if "discogs.com" not in res:
            continue
        for kind in ("release", "master"):
            marker = f"/{kind}/"
            if marker in res:
                tail = res.split(marker, 1)[1].split("/")[0].split("?")[0]
                if tail.isdigit():
                    found.append((kind, int(tail)))
    return found


def stuck_population(census_path):
    """The 5,257: Discogs provisional, decided by stage 1b alone."""
    out = []
    with io.open(census_path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            if (row.get("discogs") == "provisional"
                    and row.get("discogs_stage") == "stage1b"):
                out.append(row)
    return out


def beets_releases(beets_db, names):
    """`albumartist -> [release rows]`, only for the names we care about."""
    conn = sqlite3.connect(f"file:{beets_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    grouped: dict = {}
    for row in conn.execute("""
        SELECT albumartist, album, mb_albumid, barcode
          FROM albums
         WHERE TRIM(COALESCE(mb_albumid,'')) <> ''
           AND TRIM(COALESCE(albumartist,'')) <> ''"""):
        if row["albumartist"] in names:
            grouped.setdefault(row["albumartist"], []).append(dict(row))
    conn.close()
    return grouped


def measure(artists, grouped, out_path, arm, held_key="discogs_artist_id"):
    done = set()
    if os.path.exists(out_path):
        with io.open(out_path, encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    r = json.loads(line)
                    done.add((r["artist"], r["arm"]))

    fh = io.open(out_path, "a", encoding="utf-8", newline="\n")
    try:
        for i, row in enumerate(artists, 1):
            name = row["artist"]
            if (name, arm) in done:
                continue
            releases = grouped.get(name) or []
            rec = {
                "artist": name, "arm": arm,
                "held_discogs_artist_id": row.get(held_key),
                "n_releases_with_mbid": len(releases),
                "tried": 0, "links": [], "resolved": [], "errors": [],
            }
            for rel in releases[:RELEASES_PER_ARTIST]:
                rec["tried"] += 1
                body = mb_get(f"release/{rel['mb_albumid']}", "&inc=url-rels")
                if body.get("_err"):
                    rec["errors"].append(body["_err"][:80])
                    continue
                found = discogs_ids_in(body)
                if found:
                    rec["links"].append({"album": rel["album"],
                                         "barcode": rel["barcode"] or "",
                                         "discogs": found})
                    break          # one link is enough: stage 1b gives the other
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            if i % 10 == 0:
                print(f"  [{arm}] {i}/{len(artists)}")
    finally:
        fh.close()


def report(path):
    rows = []
    with io.open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))

    print("\n§6.4 -- a second global key for Discogs, via MB RELEASE url-rels\n")
    for arm in ("stuck", "control"):
        arm_rows = [r for r in rows if r["arm"] == arm]
        if not arm_rows:
            continue
        n = len(arm_rows)
        with_link = [r for r in arm_rows if r["links"]]
        errs = sum(1 for r in arm_rows if r["errors"] and not r["links"])
        label = {"stuck": "THE STUCK POPULATION (discogs provisional, "
                          "stage1b-only)",
                 "control": "CONTROL (releases carrying a physical barcode)"}[arm]
        print(f"  {label}")
        print(f"    artists sampled                : {n}")
        print(f"    releases probed                : {sum(r['tried'] for r in arm_rows)}")
        print(f"    artists with >=1 Discogs link  : {len(with_link)} "
              f"({len(with_link)*100/max(n,1):.1f}%)")
        print(f"    artists where every probe errored: {errs}")
        if with_link:
            kinds = Counter(k for r in with_link
                            for l in r["links"] for k, _ in l["discogs"])
            print(f"    link kinds                     : {dict(kinds)}")
        print()

    stuck = [r for r in rows if r["arm"] == "stuck"]
    ctrl = [r for r in rows if r["arm"] == "control"]
    if stuck and ctrl:
        s = sum(1 for r in stuck if r["links"]) * 100 / len(stuck)
        c = sum(1 for r in ctrl if r["links"]) * 100 / len(ctrl)
        print(f"  THE COMPARISON THAT MATTERS: {s:.1f}% on the stuck "
              f"population against {c:.1f}% on the control.")
        if c - s > 15:
            print("  -> the route works, but NOT on the population that "
                  "needs it: these releases are digital distributions and\n"
                  "     Discogs never carried them. Same conclusion as the "
                  "barcode, reached by a second road (C82).")
        elif max(s, c) < 20:
            print("  -> the route is thin EVERYWHERE, so MB release-level "
                  "url-rels are not the second key. Look elsewhere.")
        else:
            print("  -> the route reaches a real share of the stuck "
                  "population and is worth designing as a stage.")


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--census", default="import-diagnostics/verdict-census.jsonl")
    p.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    p.add_argument("--out", default="import-diagnostics/discogs-second-key.jsonl")
    p.add_argument("--n", type=int, default=80, help="artists per arm")
    p.add_argument("--seed", type=int, default=20260807)
    p.add_argument("--report-only", action="store_true")
    args = p.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:                                 # noqa: BLE001
        pass

    if args.report_only:
        report(args.out)
        return 0

    stuck = stuck_population(args.census)
    print(f"{len(stuck)} artists in the stuck population (C82's 5,257)")

    # The control: artists the census PROVED for Discogs off a barcode. Same
    # database, same probe, releases Discogs demonstrably carries.
    ctrl_all = []
    with io.open(args.census, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("discogs") == "proved" and row.get("n_barcode"):
                ctrl_all.append(row)
    print(f"{len(ctrl_all)} artists in the control (discogs proved, "
          f"barcode present)")

    random.seed(args.seed)
    stuck_s = random.sample(stuck, min(args.n, len(stuck)))
    ctrl_s = random.sample(ctrl_all, min(args.n, len(ctrl_all)))

    names = {r["artist"] for r in stuck_s} | {r["artist"] for r in ctrl_s}
    grouped = beets_releases(args.beets_db, names)
    print(f"{len(grouped)} of {len(names)} sampled names found in beets\n")

    measure(stuck_s, grouped, args.out, "stuck")
    measure(ctrl_s, grouped, args.out, "control")
    report(args.out)
    print(f"\nraw: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
