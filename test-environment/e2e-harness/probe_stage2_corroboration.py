"""P0.2 -- how often do two independent owned releases agree on the artist?

Stage 2 (spec section 5.4) is what makes refuse-by-default affordable: an id is
accepted only when two *different* owned releases of the same artist resolve to
the same artist id on the target source. If that rarely happens, almost
everything gets quarantined and the design is too strict to ship.

This measures it end to end against live APIs, using the routes P0.1 kept:

    Deezer       two ISRCs from two different owned albums -> same artist id?
    MusicBrainz  two barcodes from two different owned albums -> same artist?

Disagreements are classified, because not all of them are failures -- an ISRC
belonging to a featured guest is exactly what Stage 2 is designed to catch, and
it should show up here as a disagreement that the rule correctly refuses.

Decision rule fixed in advance (spec section 8, P0.2): above 80% proceed as
specified; 50-80% re-derive the quarantine estimate; below 50% Stage 2 is too
strict as written.

Usage:  PYTHONIOENCODING=utf-8 py -3.14 probe_stage2_corroboration.py [n_dz] [n_mb]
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
from collections import Counter

REPO = r"C:\Users\you\PycharmProjects\seekr"
BEETS = os.path.join(REPO, "beets-diagnostics", "beets.db").replace(os.sep, "/")
UA = {"User-Agent": "seekr-identity-probe/1.0 ( you@example.com )"}
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)
N_DZ = int(sys.argv[1]) if len(sys.argv) > 1 else 100
N_MB = int(sys.argv[2]) if len(sys.argv) > 2 else 40


def get(url, pause):
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=UA), timeout=30) as r:
            out = json.load(r)
    except Exception as exc:                       # noqa: BLE001 - probe
        out = {"_err": f"{type(exc).__name__}: {exc}"}
    time.sleep(pause)
    return out


c = sqlite3.connect(f"file:{BEETS}?mode=ro&immutable=1", uri=True)
c.row_factory = sqlite3.Row

# Artists (by tag artist-id) owning >=2 non-compilation albums that each carry
# at least one ISRC.
rows = c.execute("""
    SELECT a.mb_albumartistid AS aid, a.id AS album_id, a.albumartist, a.album
      FROM albums a
     WHERE a.comp = 0 AND a.mb_albumartistid <> ''
       AND a.albumartist NOT LIKE '%Various%'
       AND EXISTS (SELECT 1 FROM items i WHERE i.album_id = a.id
                    AND i.isrc IS NOT NULL AND i.isrc <> '')
""").fetchall()
by_artist = {}
for r in rows:
    by_artist.setdefault(r["aid"], []).append(dict(r))
multi = {k: v for k, v in by_artist.items() if len(v) >= 2}
print(f"artists with >=2 ISRC-bearing owned albums: {len(multi)}")


def isrcs(album_id, limit=2):
    return [r[0] for r in c.execute(
        "SELECT DISTINCT isrc FROM items WHERE album_id=? AND isrc<>'' LIMIT ?",
        (album_id, limit))]


# ------------------------------------------------------------- Deezer
random.seed(20260803)
sample = random.sample(sorted(multi), min(N_DZ, len(multi)))
print(f"\n[Deezer] two ISRCs from two different albums, n={len(sample)}")
verdict = Counter()
examples = []
for aid in sample:
    albums = random.sample(multi[aid], 2)
    got = []
    for al in albums:
        code = (isrcs(al["album_id"]) or [None])[0]
        if not code:
            got.append(None)
            continue
        d = get(f"https://api.deezer.com/track/isrc:{code}", 0.4)
        art = (d.get("artist") or {}) if not d.get("_err") else {}
        got.append((str(art.get("id")), art.get("name")) if art.get("id") else None)
    if got[0] is None or got[1] is None:
        verdict["one or both did not answer"] += 1
        continue
    if got[0][0] == got[1][0]:
        verdict["AGREE"] += 1
    else:
        verdict["disagree"] += 1
        if len(examples) < 12:
            examples.append((albums[0]["albumartist"], albums[0]["album"],
                             got[0][1], albums[1]["album"], got[1][1]))

tot = sum(verdict.values())
agree = verdict["AGREE"]
answered = tot - verdict["one or both did not answer"]
print(f"  {'AGREE':32} {agree:4}")
for k, v in verdict.items():
    if k != "AGREE":
        print(f"  {k:32} {v:4}")
if answered:
    print(f"\n  corroboration rate (of those answering): "
          f"{agree}/{answered} = {agree*100/answered:.1f}%")
print(f"  corroboration rate (of all sampled):      "
      f"{agree}/{tot} = {agree*100/max(tot,1):.1f}%")
if examples:
    print("\n  disagreements (these are what Stage 2 refuses):")
    for art, al1, n1, al2, n2 in examples:
        print(f"    {art[:26]:26} | {al1[:22]:22} -> {str(n1)[:20]:20}"
              f" | {al2[:22]:22} -> {n2}")

# -------------------------------------------------------- MusicBrainz
bar_rows = c.execute("""
    SELECT a.mb_albumartistid AS aid, a.id AS album_id, a.albumartist,
           a.album, a.barcode
      FROM albums a
     WHERE a.comp = 0 AND a.mb_albumartistid <> '' AND a.barcode <> ''
       AND a.albumartist NOT LIKE '%Various%'
""").fetchall()
mb_by = {}
for r in bar_rows:
    mb_by.setdefault(r["aid"], []).append(dict(r))
mb_multi = {k: v for k, v in mb_by.items() if len(v) >= 2}
sample = random.sample(sorted(mb_multi), min(N_MB, len(mb_multi)))
print(f"\n[MusicBrainz] two barcodes from two different albums, n={len(sample)}")

mv = Counter()
for aid in sample:
    albums = random.sample(mb_multi[aid], 2)
    got = []
    for al in albums:
        b = re.sub(r"\D", "", al["barcode"] or "")
        q = urllib.parse.quote(f"barcode:{b}")
        d = get(f"https://musicbrainz.org/ws/2/release?query={q}&fmt=json", 2.2)
        rel = (d.get("releases") or [])
        if not rel or not rel[0].get("artist-credit"):
            got.append(None)
            continue
        art = (rel[0]["artist-credit"][0] or {}).get("artist") or {}
        got.append((art.get("id"), art.get("name")) if art.get("id") else None)
    if got[0] is None or got[1] is None:
        mv["one or both did not answer"] += 1
        continue
    mv["AGREE" if got[0][0] == got[1][0] else "disagree"] += 1

mtot = sum(mv.values())
mans = mtot - mv["one or both did not answer"]
for k, v in mv.items():
    print(f"  {k:32} {v:4}")
if mans:
    print(f"\n  corroboration rate (of those answering): "
          f"{mv['AGREE']}/{mans} = {mv['AGREE']*100/mans:.1f}%")
