"""Size the cross-ref contamination behind the UNOWNED catalogue.

P0.6 judged owned albums by their file tags. 95.7% of album rows are unowned and
have no files, so that method is blind to them. This one asks a different
question about the same damage:

    the unowned catalogue arrived through the row's deezer_id / discogs_id.
    Are those ids the right artist's?

THE ANCHOR, and why it is not circular. MusicBrainz publishes url relations --
"this artist's Discogs page is /artist/1096". That statement was produced by
MusicBrainz's editors, not by our name search, so it is independent of the very
ids under test. It does inherit the row's `mb_id`, which is why the sample is
restricted to rows where **the beets file tag confirms the mb_id**: for those,
the anchor is unimpeachable and the only thing in question is the cross-ref.

That restriction is not a compromise. Those rows hold **1,266,666 unowned
albums, 75% of the whole unowned catalogue** -- so the clean stratum is also the
bulk of the population. Rows we own nothing by are 25 rows / 1,992 albums (0.1%)
and cannot be measured this way at all; that residue is reported, not guessed.

Verdicts per source:
  AGREE      MB's link names the id the row holds
  DISAGREE   MB names a DIFFERENT id -- contamination, on MB's authority
  MB_SILENT  MB publishes no link for that source; says nothing either way
  ABSENT     the row holds no id for that source

Rates are reported per ROW and weighted by UNOWNED ALBUMS, because "what share
of rows are wrong" and "what share of the catalogue is wrong" are different
questions and the second is the one B2' is scoped against.

Usage:  python probe_xref_agreement.py [N]        (default 240)
"""
import json
import os
import random
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from probe_p06_namesakes import tag_identity, SEEKR  # noqa: E402

UA = "seekr-xref-agreement/1.0 ( you@example.com )"
CACHE = "mb_urlrels.json"
DEEZER = re.compile(r"deezer\.com/(?:[a-z]{2}/)?artist/(\d+)", re.I)
DISCOGS = re.compile(r"discogs\.com/(?:[a-z]{2}/)?artist/(\d+)", re.I)
N = int(sys.argv[1]) if len(sys.argv) > 1 else 240
SEED = 20260805

try:
    cache = json.load(open(CACHE, encoding="utf-8"))
except (OSError, ValueError):
    cache = {}


def url_rels(mbid):
    if mbid in cache:
        return cache[mbid]
    q = urllib.parse.urlencode({"inc": "url-rels", "fmt": "json"})
    req = urllib.request.Request(
        f"https://musicbrainz.org/ws/2/artist/{mbid}?{q}",
        headers={"User-Agent": UA})
    out = {"error": "unreachable"}
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.load(r)
            urls = [((x.get("url") or {}).get("resource") or "")
                    for x in (d.get("relations") or [])]
            blob = " ".join(urls)
            out = {
                "deezer": sorted({int(m) for m in DEEZER.findall(blob)}),
                "discogs": sorted({int(m) for m in DISCOGS.findall(blob)}),
            }
            break
        except Exception:                                   # noqa: BLE001
            # A 503 here is MB rate limiting, not a missing artist (S14).
            time.sleep(3.0 * (attempt + 1))
    cache[mbid] = out
    json.dump(cache, open(CACHE, "w", encoding="utf-8"))
    time.sleep(2.2)
    return out


def main():
    s = sqlite3.connect(f"file:{SEEKR}?mode=ro", uri=True)
    s.row_factory = sqlite3.Row
    rows = [dict(r) for r in s.execute(
        "SELECT id, name, mb_id, deezer_id, discogs_id FROM artists")]
    unowned = dict(s.execute("SELECT artist_id, COUNT(*) FROM albums"
                             " WHERE owned=0 GROUP BY artist_id"))
    tags = tag_identity()

    pool = [r for r in rows
            if (r["mb_id"] or "").strip().lower()
            and (r["deezer_id"] or r["discogs_id"])
            and tags.get(r["id"]) == (r["mb_id"] or "").strip().lower()]
    print(f"clean stratum: {len(pool)} rows holding "
          f"{sum(unowned.get(r['id'], 0) for r in pool):,} unowned albums")

    random.seed(SEED)
    sample = random.sample(pool, min(N, len(pool)))
    print(f"sampling {len(sample)} (seed {SEED})\n")

    v = defaultdict(Counter)          # source -> verdict -> rows
    alb = defaultdict(Counter)        # source -> verdict -> unowned albums
    disagreements = []
    errors = 0

    for i, r in enumerate(sample, 1):
        d = url_rels(r["mb_id"].strip().lower())
        if "error" in d:
            errors += 1
            continue
        n_un = unowned.get(r["id"], 0)
        for src, col in (("deezer", "deezer_id"), ("discogs", "discogs_id")):
            held = r[col]
            if not held:
                verdict = "ABSENT"
            elif not d[src]:
                verdict = "MB_SILENT"
            elif int(held) in d[src]:
                verdict = "AGREE"
            else:
                verdict = "DISAGREE"
                disagreements.append(
                    (r["name"], src, held, d[src], n_un))
            v[src][verdict] += 1
            alb[src][verdict] += n_un
        if i % 40 == 0:
            print(f"  ... {i}/{len(sample)}")

    print(f"\n{'=' * 64}\nRESULTS   (MB errors: {errors})")
    for src in ("deezer", "discogs"):
        comparable = v[src]["AGREE"] + v[src]["DISAGREE"]
        ca = alb[src]["AGREE"] + alb[src]["DISAGREE"]
        print(f"\n--- {src} ---")
        for verdict in ("AGREE", "DISAGREE", "MB_SILENT", "ABSENT"):
            print(f"  {verdict:<10} {v[src][verdict]:>5} rows   "
                  f"{alb[src][verdict]:>9,} unowned albums")
        if comparable:
            print(f"  >> DISAGREEMENT: "
                  f"{100.0 * v[src]['DISAGREE'] / comparable:.1f}% of rows "
                  f"({v[src]['DISAGREE']}/{comparable})   |   "
                  f"{100.0 * alb[src]['DISAGREE'] / ca:.1f}% of their unowned "
                  f"albums ({alb[src]['DISAGREE']:,}/{ca:,})")
        else:
            print("  >> nothing comparable")

    if disagreements:
        print(f"\n=== disagreements ({len(disagreements)}), "
              f"largest catalogue first ===")
        for name, src, held, mb_says, n_un in sorted(
                disagreements, key=lambda t: -t[4])[:25]:
            print(f"  {name[:30]:<30} {src:<8} row={held:<10} "
                  f"MB={mb_says}   {n_un:,} unowned albums")


if __name__ == "__main__":
    main()
