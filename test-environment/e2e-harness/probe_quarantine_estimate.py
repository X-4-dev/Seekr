"""How much of the library ends up quarantined?

Combines the three measurable rungs of the identity ladder:

  P1  the artist's anchor namespace          — from beets tags, free
  P2  a release bridge to the target source  — from beets tags, free
  P3  MusicBrainz artist URL relationships   — sampled at 82.5% Deezer /
                                               90.0% Discogs (probe_mb_url_rels)

Whatever survives all three falls to P4 (name search + catalogue confirmation),
and only the share of P4 that cannot confirm is quarantined.
"""
import re
import sqlite3
import collections as C

BEETS = "C:/Users/you/PycharmProjects/seekr/beets-diagnostics/beets.db"
SEEKR = "C:/Users/you/PycharmProjects/seekr/beets-diagnostics/seekr.db"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)

# measured by probe_mb_url_rels.py over 80 MB-anchored artists
P3_HIT = {"Deezer": 0.825, "Discogs": 0.900}

b = sqlite3.connect(f"file:{BEETS}?mode=ro", uri=True); b.row_factory = sqlite3.Row
ds = {r["entity_id"]: r["value"] for r in b.execute(
    "SELECT entity_id,value FROM album_attributes WHERE key='data_source'")}
att = C.defaultdict(dict)
for r in b.execute("SELECT entity_id,key,value FROM album_attributes"
                   " WHERE key IN ('discogs_album_id','deezer_album_id')"):
    att[r["entity_id"]][r["key"]] = r["value"]

node_ns = C.defaultdict(set)
node_n = C.Counter()
for r in b.execute("SELECT id, mb_albumartistid, mb_albumid FROM albums"):
    a = (r["mb_albumartistid"] or "").strip()
    if not a:
        continue
    s = ds.get(r["id"]) or ("MusicBrainz" if UUID.match(a) else None)
    if s is None:
        continue
    node = (s, a)
    node_n[node] += 1
    alb = (r["mb_albumid"] or "").strip()
    if s == "MusicBrainz" and UUID.match(alb or ""):
        node_ns[node].add("MusicBrainz")
    elif s in ("Deezer", "Discogs") and alb:
        node_ns[node].add(s)
    x = att.get(r["id"], {})
    if x.get("discogs_album_id"):
        node_ns[node].add("Discogs")
    if x.get("deezer_album_id"):
        node_ns[node].add("Deezer")

NS = ("MusicBrainz", "Deezer", "Discogs")
print(f"artist nodes rebuilt from tags: {len(node_n)}\n")
print(f"{'target':<13} {'P1 anchor':>11} {'P2 bridge':>11} "
      f"{'P3 (est)':>11} {'-> P4':>11}")
p4_nodes = C.defaultdict(list)
for t in NS:
    p1 = p2 = 0
    rest = []
    for node, reach in node_ns.items():
        if node[0] == t:
            p1 += 1
        elif t in reach:
            p2 += 1
        else:
            rest.append(node)
    # P3 only applies to MB-anchored artists asking about Deezer/Discogs
    mb_rest = [n for n in rest if n[0] == "MusicBrainz"]
    p3 = round(len(mb_rest) * P3_HIT.get(t, 0.0))
    p4 = len(rest) - p3
    p4_nodes[t] = rest[:]           # upper bound population
    tot = len(node_n)
    print(f"{t:<13} {p1:>7} {p1/tot:>5.0%} {p2:>7} {p2/tot:>5.0%} "
          f"{p3:>7} {p3/tot:>5.0%} {p4:>7} {p4/tot:>5.0%}")

# ---- how big is a quarantined catalogue likely to be? -------------------
s = sqlite3.connect(f"file:{SEEKR}?mode=ro", uri=True); s.row_factory = sqlite3.Row
print("\nalbums per artist contributed by each source, in the CURRENT library")
for col, label in (("mb_release_group_id", "MusicBrainz"),
                   ("deezer_album_id", "Deezer"),
                   ("discogs_master_id", "Discogs")):
    rows = [r[0] for r in s.execute(
        f"SELECT COUNT(*) FROM albums WHERE {col} IS NOT NULL"
        f" GROUP BY artist_id")]
    rows.sort()
    if not rows:
        continue
    print(f"  {label:<12} artists with any: {len(rows):>6}   "
          f"median {rows[len(rows)//2]:>4}   mean {sum(rows)/len(rows):>6.1f}")

print("\nNOTE: P4 is not the same as quarantined. P4 = name search + catalogue")
print("confirmation; only the share that FAILS confirmation is quarantined, and")
print("a name search that returns the right artist confirms and is kept.")
