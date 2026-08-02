"""Ground truth, tightened.

Two confounds in the raw comparison:
  * beets' mb_albumartistid is not always an MBID -- with the discogs plugin it
    can hold a Discogs artist id ("866", "410770"). Only UUIDs are usable.
  * an album credited to a collaboration ("Dimension & Culture Shock") carries
    the COLLABORATION's id, which matches neither row. That is not evidence of
    misplacement.

So the only claim made here is the narrow one that is actually proof:

    the files of an album sitting on row A are tagged with row B's mb_id,
    where A and B are the two rows of the same-name group

That cannot be produced by a mis-resolved cross-reference -- beets got the id
from the audio, not from the name -- so it is a move list, not a heuristic.
"""
import os
import re
import sqlite3
from collections import defaultdict

from disamb import connect, groups

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                  r"[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
BEETS = "C:/Users/you/PycharmProjects/seekr/beets-diagnostics/beets.db"

b = sqlite3.connect(f"file:{BEETS}?mode=ro", uri=True)
b.row_factory = sqlite3.Row
album_dir = {}
for r in b.execute("SELECT album_id, path FROM items"
                   " WHERE album_id IS NOT NULL"):
    if r["album_id"] in album_dir:
        continue
    p = r["path"]
    if isinstance(p, bytes):
        p = p.decode("utf-8", "replace")
    album_dir[r["album_id"]] = os.path.dirname(p).replace("\\", "/")
meta = {r["id"]: dict(r) for r in b.execute(
    "SELECT id, albumartist, album, mb_albumartistid FROM albums")}
by_tail = {}
for aid, d in album_dir.items():
    parts = d.rstrip("/").split("/")
    if len(parts) >= 2:
        by_tail.setdefault("/".join(parts[-2:]), []).append(aid)

conn = connect()
gs = groups(conn)
rows = [r for g in gs for r in g["rows"]]
ids = [r["id"] for r in rows]
iph = ",".join("?" * len(ids))
owned = defaultdict(list)
for a in conn.execute(
        f"SELECT id, artist_id, title, path FROM albums"
        f" WHERE artist_id IN ({iph}) AND owned=1 AND path IS NOT NULL"
        f"   AND path != ''", ids):
    owned[a["artist_id"]].append(dict(a))

stat = defaultdict(int)
moves = defaultdict(list)          # group name -> (album, from_row, to_row)
confirms = defaultdict(int)        # artist_id -> n albums the files confirm
for g in gs:
    rs = g["rows"]
    mbids = {(r.get("mb_id") or "").strip().lower(): r["id"]
             for r in rs if r.get("mb_id")}
    for r in rs:
        own_mb = (r.get("mb_id") or "").strip().lower()
        for a in owned.get(r["id"], []):
            tail = a["path"].replace("\\", "/").rstrip("/")
            cands = by_tail.get(tail)
            if not cands:
                stat["not in beets"] += 1
                continue
            tags = {(meta[c].get("mb_albumartistid") or "").strip().lower()
                    for c in cands}
            tags = {t for t in tags if UUID.match(t)}
            if not tags:
                stat["tag is not an MBID (discogs plugin) or absent"] += 1
                continue
            if own_mb and own_mb in tags:
                stat["files confirm the row it sits on"] += 1
                confirms[r["id"]] += 1
            elif tags & set(mbids):
                other = mbids[sorted(tags & set(mbids))[0]]
                stat["FILES NAME THE OTHER ROW OF THIS GROUP"] += 1
                moves[g["name"]].append((a, r["id"], other))
            else:
                stat["files name a third artist (collaboration etc.)"] += 1

print("=== owned albums on same-name rows, judged by their file tags ===")
tot = sum(stat.values())
for k, v in sorted(stat.items(), key=lambda kv: -kv[1]):
    print(f"  {v:>5} ({v/tot:>4.0%})  {k}")

print(f"\n=== the move list ===")
print(f"{len(moves)} groups hold an owned album whose FILES name the other row\n")
gm = {g["name"]: g for g in groups(conn)}
for name, ms in sorted(moves.items(), key=lambda kv: -len(kv[1])):
    g = gm[name]
    print(f"  {name}  [shipped bucket: {g['bucket']}]  {len(ms)} album(s)")
    froms = defaultdict(int)
    for a, frm, to in ms:
        froms[(frm, to)] += 1
    for (frm, to), n in froms.items():
        kept = confirms.get(frm, 0)
        print(f"      move {n} from row {frm} -> row {to}"
              f"   (row {frm} keeps {kept} the files do confirm)")
    for a, frm, to in ms[:5]:
        print(f"        {a['title'][:44]:<44} {a['path']}")
