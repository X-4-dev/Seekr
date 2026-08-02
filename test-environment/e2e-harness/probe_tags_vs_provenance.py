"""Cross-check: where the file tags give a direction, does signal B agree?

The tags are the only proof-grade evidence available, so they are the yardstick
the inferred signals should be measured against -- not the other way round.
"""
import os
import re
import sqlite3
from collections import defaultdict

from disamb import connect, groups, overlap

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                  r"[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
b = sqlite3.connect(
    "file:C:/Users/you/PycharmProjects/seekr/beets-diagnostics/beets.db?mode=ro",
    uri=True)
b.row_factory = sqlite3.Row
album_dir = {}
for r in b.execute("SELECT album_id, path FROM items WHERE album_id IS NOT NULL"):
    if r["album_id"] not in album_dir:
        p = r["path"]
        album_dir[r["album_id"]] = os.path.dirname(
            p.decode("utf-8", "replace") if isinstance(p, bytes) else p
        ).replace("\\", "/")
meta = {r["id"]: (r["mb_albumartistid"] or "").strip().lower()
        for r in b.execute("SELECT id, mb_albumartistid FROM albums")}
by_tail = {}
for aid, d in album_dir.items():
    parts = d.rstrip("/").split("/")
    if len(parts) >= 2:
        by_tail.setdefault("/".join(parts[-2:]), []).append(aid)

conn = connect()
gs = groups(conn)
ids = [r["id"] for g in gs for r in g["rows"]]
iph = ",".join("?" * len(ids))
owned = defaultdict(list)
for a in conn.execute(
        f"SELECT artist_id, title, path FROM albums WHERE artist_id IN ({iph})"
        f" AND owned=1 AND path IS NOT NULL AND path != ''", ids):
    owned[a["artist_id"]].append(dict(a))

print(f"{'group':<24} {'tags say':<26} {'signal B says':<22} agree?")
agree = disagree = bsilent = 0
for g in gs:
    rs = sorted(g["rows"], key=lambda r: -(r.get("album_count") or 0))
    big, small = rs[0], rs[1]
    mbids = {(r.get("mb_id") or "").lower(): r["id"] for r in rs if r.get("mb_id")}
    misplaced = defaultdict(int)
    for r in rs:
        own = (r.get("mb_id") or "").lower()
        for a in owned.get(r["id"], []):
            c = by_tail.get(a["path"].replace("\\", "/").rstrip("/"))
            if not c:
                continue
            tags = {meta[x] for x in c if UUID.match(meta.get(x) or "")}
            if tags and own not in tags and (tags & set(mbids)):
                misplaced[r["id"]] += 1
    if not misplaced:
        continue
    strip_t = max(misplaced, key=lambda k: misplaced[k])
    tags_say = f"strip {strip_t} ({misplaced[strip_t]} album)"

    # signal B, exactly as the prototype computes it
    same, _d, _t, _A, _B = overlap(conn, big["id"], small["id"])
    if not same:
        b_say, mark = "no overlap -> silent", "B has nothing to say"
        bsilent += 1
    else:
        cb = sum(1 for ea, _eb in same.values()
                 if any(x["mb_release_group_id"] for x in ea))
        cs = sum(1 for _ea, eb in same.values()
                 if any(x["mb_release_group_id"] for x in eb))
        if cb == cs:
            b_say, mark = f"silent ({cb}/{cs})", "B has nothing to say"
            bsilent += 1
        else:
            thief = small["id"] if cs < cb else big["id"]
            b_say = f"strip {thief} ({cb}/{cs})"
            if thief == strip_t:
                mark, _ = "AGREE", agree
                agree += 1
            else:
                mark = "OPPOSITE"
                disagree += 1
    print(f"{g['name'][:24]:<24} {tags_say:<26} {b_say:<22} {mark}")

print(f"\n  tags and signal B agree   : {agree}")
print(f"  they name OPPOSITE rows   : {disagree}")
print(f"  signal B says nothing     : {bsilent}")
