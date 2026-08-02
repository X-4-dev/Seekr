"""Combined coverage of the identity ladder, per (artist, target source).

The rungs overlap heavily -- an artist may have a release bridge AND an ISRC AND
a barcode -- so they cannot be summed. This walks every artist node and records
the FIRST rung that would prove each target namespace.

P5 (MusicBrainz artist URL relationships) is the one rung not readable from a
local database; it is applied as the sampled hit rate from probe_mb_url_rels.py
(82.5% Deezer, 90.0% Discogs over n=80) to the MB-anchored artists that reach it.
"""
import re
import sqlite3
import collections as C

BEETS = "C:/Users/you/PycharmProjects/seekr/beets-diagnostics/beets.db"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)
P5_HIT = {"Deezer": 0.825, "Discogs": 0.900}
# barcode -> MusicBrainz measured 19/20 exact; barcode -> Discogs is plausible
# (Discogs supports barcode search) but UNTESTED, so it is not credited here.
BARCODE_TARGETS = ("MusicBrainz",)

c = sqlite3.connect(f"file:{BEETS}?mode=ro", uri=True)
c.row_factory = sqlite3.Row
ds = {r["entity_id"]: r["value"] for r in c.execute(
    "SELECT entity_id,value FROM album_attributes WHERE key='data_source'")}

node_of, node_n = {}, C.Counter()
for r in c.execute("SELECT id, mb_albumartistid FROM albums"):
    a = (r["mb_albumartistid"] or "").strip()
    if not a:
        continue
    s = ds.get(r["id"]) or ("MusicBrainz" if UUID.match(a) else None)
    if s is None:
        continue
    node_of[r["id"]] = (s, a)
    node_n[(s, a)] += 1

alb_attr = C.defaultdict(set)
for r in c.execute("SELECT entity_id,key FROM album_attributes"
                   " WHERE key IN ('discogs_album_id','deezer_album_id')"):
    alb_attr[r["entity_id"]].add(r["key"])
item_alb = {r["id"]: r["album_id"] for r in c.execute(
    "SELECT id, album_id FROM items WHERE album_id IS NOT NULL")}
for r in c.execute("SELECT entity_id,key FROM item_attributes"
                   " WHERE key IN ('discogs_album_id','deezer_album_id')"):
    ab = item_alb.get(r["entity_id"])
    if ab is not None:
        alb_attr[ab].add(r["key"])

bridge = C.defaultdict(set)
for ab, node in node_of.items():
    m = alb_attr.get(ab, set())
    if "discogs_album_id" in m:
        bridge[node].add("Discogs")
    if "deezer_album_id" in m:
        bridge[node].add("Deezer")

isrc, barcode = set(), set()
for r in c.execute("SELECT album_id FROM items"
                   " WHERE isrc IS NOT NULL AND isrc!='' AND album_id IS NOT NULL"):
    n = node_of.get(r["album_id"])
    if n:
        isrc.add(n)
for r in c.execute("SELECT id FROM albums WHERE barcode IS NOT NULL AND barcode!=''"):
    n = node_of.get(r["id"])
    if n:
        barcode.add(n)

NS = ("MusicBrainz", "Deezer", "Discogs")
print(f"artist nodes: {len(node_n)}\n")
print(f"{'target':<12} {'P1 anchor':>10} {'P2 bridge':>10} {'P3 barcode':>11} "
      f"{'P4 ISRC':>9} {'P5 MB-rel':>10} {'-> P6 name':>11}")
rows = {}
for t in NS:
    tally = C.Counter()
    for node in node_n:
        if node[0] == t:
            tally["P1"] += 1
        elif t in bridge[node]:
            tally["P2"] += 1
        elif t in BARCODE_TARGETS and node in barcode:
            tally["P3"] += 1
        elif t == "Deezer" and node in isrc:
            tally["P4"] += 1
        elif node[0] == "MusicBrainz" and t in P5_HIT:
            tally["P5"] += 1
        else:
            tally["P6"] += 1
    # P5 is probabilistic: only the sampled share actually resolves
    miss = round(tally["P5"] * (1 - P5_HIT.get(t, 0)))
    tally["P5"] -= miss
    tally["P6"] += miss
    rows[t] = tally
    tot = len(node_n)
    print(f"{t:<12} " + " ".join(
        f"{tally[k]:>6}{tally[k]/tot:>5.0%}" if k in ("P1",) else
        f"{tally[k]:>5}{tally[k]/tot:>5.0%}" for k in
        ("P1", "P2", "P3", "P4", "P5", "P6")))

print()
tot = len(node_n) * 3
p6 = sum(r["P6"] for r in rows.values())
print(f"(artist, source) pairs total          : {tot}")
print(f"proven without a name search          : {tot - p6} ({(tot-p6)/tot:.1%})")
print(f"falling through to P6 (name + confirm): {p6} ({p6/tot:.1%})")
print()
print("Reaching P6 is NOT the same as quarantined: P6 confirms against the")
print("artist's own catalogue, and only the share that FAILS is quarantined.")
