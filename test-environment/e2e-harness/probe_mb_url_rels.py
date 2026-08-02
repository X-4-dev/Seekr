"""How often does MusicBrainz itself link an artist to Deezer / Discogs?

That is rung P3 of the design's identity ladder, and it is the only rung whose
coverage cannot be measured from the databases we already hold. Samples real
MB-anchored artists from the production snapshot and asks MB for the artist's
URL relationships -- the same request shape main.py:1519 already makes one level
down, at release-group level.
"""
import json
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter

from disamb import connect

UA = "seekr-disambiguation-probe/1.0 ( you@example.com )"
DEEZER = re.compile(r"deezer\.com/(?:[a-z]{2}/)?artist/(\d+)", re.I)
DISCOGS = re.compile(r"discogs\.com/(?:[a-z]{2}/)?artist/(\d+)", re.I)
N = int(sys.argv[1]) if len(sys.argv) > 1 else 60


def rels(mbid):
    q = urllib.parse.urlencode({"inc": "url-rels", "fmt": "json"})
    req = urllib.request.Request(
        f"https://musicbrainz.org/ws/2/artist/{mbid}?{q}",
        headers={"User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception as exc:
            if attempt == 2:
                return {"error": str(exc)}
            time.sleep(3.0)
    return {"error": "unreachable"}


conn = connect()
# MB-anchored rows holding a real catalogue -- the population P3 would serve.
rows = [dict(r) for r in conn.execute(
    """SELECT a.id, a.name, a.mb_id, a.deezer_id, a.discogs_id,
              (SELECT COUNT(*) FROM albums al WHERE al.artist_id=a.id) n
         FROM artists a
        WHERE a.mb_id IS NOT NULL AND a.mb_id != ''
     ORDER BY a.id""")]
random.seed(20260803)
sample = random.sample(rows, min(N, len(rows)))
print(f"sampling {len(sample)} MB-anchored artists of {len(rows)}\n")

tally = Counter()
for i, r in enumerate(sample, 1):
    d = rels(r["mb_id"])
    time.sleep(2.2)
    if "error" in d:
        tally["MB error"] += 1
        continue
    urls = [((x.get("url") or {}).get("resource") or "")
            for x in (d.get("relations") or [])]
    blob = " ".join(urls)
    dz = DEEZER.search(blob)
    dg = DISCOGS.search(blob)
    tally["has Deezer link"] += bool(dz)
    tally["has Discogs link"] += bool(dg)
    tally["has both"] += bool(dz and dg)
    tally["has neither"] += not (dz or dg)
    tally["total"] += 1
    if i <= 12:
        print(f"  {r['name'][:26]:<26} albums={r['n']:<5} "
              f"deezer={'yes' if dz else '-':<4} discogs={'yes' if dg else '-':<4} "
              f"({len(urls)} url-rels)")
    if i % 20 == 0:
        print(f"  ...{i}/{len(sample)}")

t = tally["total"] or 1
print(f"\n=== P3 coverage over {t} sampled MB-anchored artists ===")
for k in ("has Deezer link", "has Discogs link", "has both", "has neither",
          "MB error"):
    print(f"  {tally[k]:>4} ({tally[k]/t:>5.1%})  {k}")
