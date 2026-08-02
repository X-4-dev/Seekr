"""Measure, over every row of every same-name group, where its stored
similar-artist edges actually came from -- and what signal D looks like when
it uses ONLY the identity-keyed half.

For each row: ask ListenBrainz what it says for that row's own mb_id, and
compare with the persisted artist_similar edges.

  stored edges, LB says nothing        -> the edges are Last.fm's answer for
                                          the NAME. For a same-name group that
                                          is the OTHER artist's neighbourhood.
  stored edges mostly inside LB's list -> identity-keyed, trustworthy.

Cached to lb_sweep.json so re-runs are free.
"""
import json
import os
import time
import urllib.parse
import urllib.request
from collections import defaultdict

from disamb import connect, groups, jaccard
from matching import normalize_title

ALGO = ("session_based_days_7500_session_300_contribution_5_"
        "threshold_10_limit_100_filter_True_skip_30")
BASE = "https://labs.api.listenbrainz.org/similar-artists/json"
CACHE = "lb_sweep.json"

try:
    cache = json.load(open(CACHE, encoding="utf-8"))
except (OSError, ValueError):
    cache = {}


def lb_similar(mbid):
    if mbid in cache:
        return cache[mbid]
    url = f"{BASE}?{urllib.parse.urlencode({'artist_mbids': mbid, 'algorithm': ALGO})}"
    req = urllib.request.Request(url, headers={"User-Agent": "seekr-probe/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        out = sorted({normalize_title((e.get("name") or e.get("artist_name") or "").strip())
                      for e in data if isinstance(e, dict)} - {""}) \
            if isinstance(data, list) else None
    except Exception as exc:
        out = {"error": f"{type(exc).__name__}: {exc}"}
    cache[mbid] = out
    time.sleep(1.05)
    return out


conn = connect()
gs = groups(conn)
rows = [r for g in gs for r in g["rows"]]
ids = [r["id"] for r in rows]
iph = ",".join("?" * len(ids))
stored = defaultdict(set)
for r in conn.execute(
        f"SELECT artist_id, neighbor_norm FROM artist_similar"
        f" WHERE artist_id IN ({iph})", ids):
    if r["neighbor_norm"]:
        stored[r["artist_id"]].add(r["neighbor_norm"])

print(f"probing ListenBrainz for {len(rows)} rows "
      f"({sum(1 for r in rows if (r.get('mb_id') or '') not in cache)} "
      f"uncached, ~1 s each)\n")

kinds = defaultdict(int)
live = {}
try:
    for i, r in enumerate(rows):
        mb = (r.get("mb_id") or "").strip()
        if not mb:
            kinds["row has no mb_id (LB never called)"] += 1
            continue
        res = lb_similar(mb)
        if isinstance(res, dict):
            kinds["LB error"] += 1
            continue
        live[r["id"]] = set(res or ())
        s = stored.get(r["id"]) or set()
        if not s:
            kinds["no stored edges"] += 1
        elif not res:
            kinds["stored edges but LB says NOTHING -> Last.fm by name"] += 1
        else:
            share = len(s & set(res)) / len(s)
            if share >= 0.9:
                kinds["stored edges >=90% inside LB -> identity-keyed"] += 1
            elif share >= 0.4:
                kinds["stored edges 40-90% inside LB -> mixed"] += 1
            else:
                kinds["stored edges <40% inside LB -> mostly Last.fm"] += 1
        if (i + 1) % 25 == 0:
            print(f"  ...{i+1}/{len(rows)}")
finally:
    json.dump(cache, open(CACHE, "w", encoding="utf-8"))

print("\n=== where the persisted artist_similar edges came from ===")
tot = sum(kinds.values())
for k, v in sorted(kinds.items(), key=lambda kv: -kv[1]):
    print(f"  {v:>4} ({v/tot:>4.0%})  {k}")

print("\n=== signal D recomputed on the identity-keyed half only ===")
have = both = 0
dist = defaultdict(int)
top = []
for g in gs:
    rs = sorted(g["rows"], key=lambda r: -(r.get("album_count") or 0))
    a, b = rs[0]["id"], rs[1]["id"]
    la, lb_ = live.get(a), live.get(b)
    if la is None or lb_ is None:
        continue
    have += 1
    if not la or not lb_:
        dist["one side has no LB data"] += 1
        continue
    both += 1
    j = jaccard(la, lb_)
    top.append((j, g["name"], len(la), len(lb_)))
    dist["0.00 (disjoint)" if j == 0 else
         ("0 < j < 0.10" if j < 0.10 else
          ("0.10 <= j < 0.25" if j < 0.25 else ">= 0.25"))] += 1
print(f"  groups where LB answered for BOTH rows: {both}/{len(gs)}")
for k, v in sorted(dist.items(), key=lambda kv: -kv[1]):
    print(f"    {v:>4}  {k}")
if top:
    print("\n  highest LB-only jaccard:")
    for j, n, na, nb in sorted(top, reverse=True)[:10]:
        print(f"    {j:.3f}  {n[:30]:<30} ({na}/{nb})")
