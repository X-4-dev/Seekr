"""Signal A, extended (hand-off 5.2e).

The prototype fetches MB's /artist and keeps only `disambiguation`, discarding
type (Person/Group), country, life-span and — with inc=aliases+tags, still ONE
request — aliases and tags.

Signals B, C and D are all derived from data that the mis-resolved cross-ref
itself produced, so they agree with the contamination. Signal A is the only one
that is independent of our database. This measures how far it can be pushed on
one request per row.

Cached to mb_full.json.
"""
import json
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict

from disamb import connect, groups

CACHE = "mb_full.json"
UA = "seekr-disambiguation-probe/1.0 ( you@example.com )"
BASE = "https://musicbrainz.org/ws/2/artist/"

try:
    cache = json.load(open(CACHE, encoding="utf-8"))
except (OSError, ValueError):
    cache = {}


def mb_artist(mbid):
    if mbid in cache:
        return cache[mbid]
    q = urllib.parse.urlencode({"inc": "aliases+tags", "fmt": "json"})
    req = urllib.request.Request(
        f"{BASE}{mbid}?{q}", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.load(r)
        out = {
            "name": d.get("name"),
            "disambiguation": d.get("disambiguation") or "",
            "type": d.get("type"),
            "country": d.get("country"),
            "area": ((d.get("area") or {}).get("name")),
            "begin": ((d.get("life-span") or {}).get("begin")),
            "end": ((d.get("life-span") or {}).get("end")),
            "gender": d.get("gender"),
            "tags": sorted({(t.get("name") or "").lower()
                            for t in (d.get("tags") or [])} - {""}),
            "aliases": sorted({(a.get("name") or "")
                               for a in (d.get("aliases") or [])} - {""}),
        }
    except Exception as exc:
        out = {"error": f"{type(exc).__name__}: {exc}"}
    cache[mbid] = out
    time.sleep(1.1)
    return out


conn = connect()
gs = groups(conn)
rows = [r for g in gs for r in g["rows"]]
todo = [r for r in rows if (r.get("mb_id") or "") not in cache]
print(f"{len(rows)} rows, {len(todo)} uncached (~1.1 s each)\n")

try:
    for i, r in enumerate(rows):
        if r.get("mb_id"):
            mb_artist(r["mb_id"])
        if (i + 1) % 40 == 0:
            print(f"  ...{i+1}/{len(rows)}")
            json.dump(cache, open(CACHE, "w", encoding="utf-8"))
finally:
    json.dump(cache, open(CACHE, "w", encoding="utf-8"))

# ---------------------------------------------------------------- coverage
fields = defaultdict(int)
ok = 0
for r in rows:
    d = cache.get(r.get("mb_id") or "")
    if not d or "error" in d:
        continue
    ok += 1
    for f in ("disambiguation", "type", "country", "begin", "end", "tags",
              "aliases", "area"):
        if d.get(f):
            fields[f] += 1
print(f"\n=== field coverage over {ok}/{len(rows)} resolvable rows ===")
for f, n in sorted(fields.items(), key=lambda kv: -kv[1]):
    print(f"  {f:<16} {n:>4} ({n/ok:>4.0%})")


# ------------------------------------------------- what separates a group
def year(s):
    try:
        return int((s or "")[:4])
    except ValueError:
        return None


print("\n=== what each field can decide, per group ===")
decide = defaultdict(int)
detail = []
for g in gs:
    rs = sorted(g["rows"], key=lambda r: -(r.get("album_count") or 0))[:2]
    ds = [cache.get(r.get("mb_id") or "") for r in rs]
    if not all(ds) or any("error" in (d or {}) for d in ds):
        decide["unresolvable"] += 1
        continue
    reasons = []
    dis = [d["disambiguation"] for d in ds]
    if all(dis) and dis[0] != dis[1]:
        reasons.append("disambiguation")
    ty = [d.get("type") for d in ds]
    if all(ty) and ty[0] != ty[1]:
        reasons.append("type")
    co = [d.get("country") for d in ds]
    if all(co) and co[0] != co[1]:
        reasons.append("country")
    ar = [d.get("area") for d in ds]
    if all(ar) and ar[0] != ar[1]:
        reasons.append("area")
    b = [year(d.get("begin")) for d in ds]
    e = [year(d.get("end")) for d in ds]
    # non-overlapping active spans
    lo = [b[i] for i in (0, 1)]
    hi = [e[i] or 2026 for i in (0, 1)]
    if all(lo) and (hi[0] < lo[1] or hi[1] < lo[0]):
        reasons.append("life-span disjoint")
    tg = [set(d.get("tags") or ()) for d in ds]
    if tg[0] and tg[1] and not (tg[0] & tg[1]):
        reasons.append("tags disjoint")
    if reasons:
        decide["separated"] += 1
        for x in reasons:
            decide["by " + x] += 1
    else:
        decide["no separation"] += 1
    detail.append((g["name"], reasons, ds))

print(f"  groups: {len(gs)}")
for k in ("separated", "no separation", "unresolvable"):
    print(f"    {decide[k]:>4}  {k}")
print("  which field did it (a group can be separated by several):")
for k, v in sorted(decide.items(), key=lambda kv: -kv[1]):
    if k.startswith("by "):
        print(f"    {v:>4}  {k}")

print("\n=== groups NOT separated by any MB field ===")
for name, reasons, ds in detail:
    if reasons:
        continue
    print(f"  {name}")
    for d in ds:
        print(f"      {d.get('type')}/{d.get('country')}/"
              f"{(d.get('begin') or '?')}-{(d.get('end') or '')}  "
              f"{d.get('disambiguation')!r}  tags={(d.get('tags') or [])[:4]}")

print("\n=== does the extension rescue groups the disambiguation alone misses? ===")
only_ext = [n for n, rs, _ in detail if rs and "disambiguation" not in rs]
print(f"  {len(only_ext)} groups separated by type/country/area/life-span/tags "
      f"but NOT by the disambiguation comment:")
for n in only_ext:
    print(f"    {n}")
