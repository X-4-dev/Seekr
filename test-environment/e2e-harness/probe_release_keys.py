"""Section 2.3 / 5.8 -- per-artist release-key coverage, and Stage 1's expected
reach once P0.1's measured answer rates are applied.

Key availability is not reach. An artist having a barcode only helps if the
target source answers barcode lookups, and P0.1 measured that they do so at very
different rates per source. This applies those rates to the census.

Usage:  PYTHONIOENCODING=utf-8 py -3.14 probe_release_keys.py
"""
import os
import re
import sqlite3
from collections import Counter, defaultdict

REPO = r"C:\Users\you\PycharmProjects\seekr"
BEETS = os.path.join(REPO, "beets-diagnostics", "beets.db").replace(os.sep, "/")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)

# Measured by probe_stage1_endpoints.py, n=30 each, 2026-08-03.
# (route -> share of real keys that returned a release)
RATE = {
    ("deezer", "isrc"): 1.00,
    ("deezer", "barcode"): 0.467,        # below the 50% bar -> dropped
    ("musicbrainz", "isrc"): 0.967,
    ("musicbrainz", "barcode"): 0.967,
    ("musicbrainz", "catno"): 0.767,
    ("discogs", "barcode"): 0.633,
    ("discogs", "catno"): 0.900,
}
DROPPED = {("deezer", "barcode")}

c = sqlite3.connect(f"file:{BEETS}?mode=ro&immutable=1", uri=True)
c.row_factory = sqlite3.Row

alb = {r["id"]: r for r in c.execute(
    "SELECT id, mb_albumartistid, barcode, catalognum, label, comp FROM albums")}
ds = {r[0]: r[1] for r in c.execute(
    "SELECT entity_id, value FROM album_attributes WHERE key='data_source'")}
isrc_alb = {r[0] for r in c.execute(
    "SELECT DISTINCT album_id FROM items WHERE isrc IS NOT NULL AND isrc<>''")}

nodes = defaultdict(list)
for aid, r in alb.items():
    v = (r["mb_albumartistid"] or "").strip()
    if not v:
        continue
    if UUID.match(v):
        ns = "musicbrainz"
    else:
        d = ds.get(aid)
        ns = ("deezer" if d == "Deezer"
              else "discogs" if d == "Discogs" else "numeric?")
    nodes[(ns, v)].append(aid)

N = len(nodes)
print(f"artist nodes: {N}\n")


def keys_for(album_ids):
    """Which release keys this artist holds on at least one owned album."""
    k = set()
    for a in album_ids:
        if alb[a]["comp"]:
            continue                      # compilations are excluded (trap 1)
        if a in isrc_alb:
            k.add("isrc")
        if (alb[a]["barcode"] or "").strip():
            k.add("barcode")
        if (alb[a]["catalognum"] or "").strip() and (alb[a]["label"] or "").strip():
            k.add("catno")
    return k

have = Counter()
reach = defaultdict(lambda: Counter())
for (ns, _), album_ids in nodes.items():
    k = keys_for(album_ids)
    for key in k:
        have[key] += 1
    if k:
        have["any"] += 1
    else:
        have["none"] += 1
    for target in ("musicbrainz", "deezer", "discogs"):
        if target == ns:
            reach[target]["stage0_tags"] += 1      # already in the tags
            continue
        usable = [(target, kk) for kk in k
                  if (target, kk) in RATE and (target, kk) not in DROPPED]
        if not usable:
            reach[target]["stage3_only"] += 1
            continue
        # P(at least one route answers), routes assumed independent
        miss = 1.0
        for route in usable:
            miss *= (1 - RATE[route])
        reach[target]["stage1_expected"] += (1 - miss)
        reach[target]["stage1_haskey"] += 1

print("KEY AVAILABILITY (>=1 non-compilation owned album)")
for k in ("isrc", "barcode", "catno", "any", "none"):
    print(f"  {k:8} {have[k]:6}  ({have[k]*100/N:5.1f}%)")

print("\nSTAGE 1 EXPECTED REACH, per target source")
print(f"  {'target':12} {'in tags':>9} {'has key':>9} {'expected':>10} "
      f"{'no key':>8}   {'-> Stage 3':>11}")
for t in ("musicbrainz", "deezer", "discogs"):
    r = reach[t]
    exp = r["stage1_expected"]
    s3 = r["stage3_only"] + (r["stage1_haskey"] - exp)
    print(f"  {t:12} {r['stage0_tags']:9} {r['stage1_haskey']:9} "
          f"{exp:10.0f} {r['stage3_only']:8}   {s3:11.0f}")

tot_pairs = N * 3
proved = sum(reach[t]["stage0_tags"] + reach[t]["stage1_expected"]
             for t in ("musicbrainz", "deezer", "discogs"))
print(f"\n  (artist, source) pairs           {tot_pairs:8}")
print(f"  reached by tags or Stage 1       {proved:8.0f}  "
      f"({proved*100/tot_pairs:.1f}%)")
print(f"  falling to Stage 3               {tot_pairs-proved:8.0f}  "
      f"({(tot_pairs-proved)*100/tot_pairs:.1f}%)")
print("\nNote: 'expected' assumes routes fail independently, which is optimistic"
      "\n(an album missing from a source is likely missing by every key). Treat"
      "\nit as an upper bound; P0.2 measures the real end-to-end rate.")
